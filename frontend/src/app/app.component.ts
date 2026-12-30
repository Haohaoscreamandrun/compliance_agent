import {
  afterNextRender,
  Component,
  computed,
  DestroyRef,
  ElementRef,
  inject,
  OnInit,
  signal,
  viewChild,
} from '@angular/core';
import { background, BackgroundHandle, contour, fluid } from 'asciify-engine/kit';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { FormsModule } from '@angular/forms';
import { MatButtonModule } from '@angular/material/button';
import { MatCardModule } from '@angular/material/card';
import { MatCheckboxModule } from '@angular/material/checkbox';
import { MatChipsModule } from '@angular/material/chips';
import { MatDialog, MatDialogModule } from '@angular/material/dialog';
import { MatFormFieldModule } from '@angular/material/form-field';
import { MatInputModule } from '@angular/material/input';
import { MatProgressBarModule } from '@angular/material/progress-bar';
import { MatSelectModule } from '@angular/material/select';
import { MatSidenavModule } from '@angular/material/sidenav';
import { MatSnackBar, MatSnackBarModule } from '@angular/material/snack-bar';
import { MatToolbarModule } from '@angular/material/toolbar';
import { catchError, forkJoin, of, Subscription, switchMap } from 'rxjs';

import { BboxSvgViewerComponent } from './components/bbox-svg-viewer/bbox-svg-viewer.component';
import type {
  BillingDialogComponent,
  BillingDialogData,
} from './components/billing-dialog/billing-dialog.component';
import { CopilotAuditPanelComponent } from './components/copilot-audit-panel/copilot-audit-panel.component';
import {
  EntityAliasDialogComponent,
  EntityAliasDialogData,
} from './components/entity-alias-dialog/entity-alias-dialog.component';
import {
  JoinCompanyDialogComponent,
  JoinCompanyDialogData,
} from './components/join-company-dialog/join-company-dialog.component';
import type {
  UploadDialogComponent,
  UploadDialogData,
  UploadDialogResult,
} from './components/upload-dialog/upload-dialog.component';
import {
  AccessRequestOut,
  AphiaLookupResponse,
  BillingSummaryResponse,
  CitationRef,
  ComplianceAuditReport,
  DocType,
  DocumentSummary,
  DocumentUploadResponse,
  EntityAlias,
  MeResponse,
  RegistryLookupResponse,
} from './models/compliance.models';
import { ComplianceApiService, extractApiErrorMessage } from './services/compliance-api.service';

@Component({
  selector: 'app-root',
  imports: [
    FormsModule,
    MatToolbarModule,
    MatButtonModule,
    MatCardModule,
    MatCheckboxModule,
    MatChipsModule,
    MatDialogModule,
    MatFormFieldModule,
    MatInputModule,
    MatProgressBarModule,
    MatSelectModule,
    MatSidenavModule,
    MatSnackBarModule,
    BboxSvgViewerComponent,
    CopilotAuditPanelComponent,
  ],
  templateUrl: './app.component.html',
  styleUrl: './app.component.scss',
})
export class AppComponent implements OnInit {
  private readonly api = inject(ComplianceApiService);
  private readonly destroyRef = inject(DestroyRef);
  private readonly dialog = inject(MatDialog);
  private readonly snackBar = inject(MatSnackBar);

  private docsSub?: Subscription;
  private baselineSub?: Subscription;
  private moaSub?: Subscription;
  private auditSub?: Subscription;
  private contourBg?: BackgroundHandle;
  private preloadAbort?: AbortController;
  private readonly preloadedPageUrls = new Set<string>();

  readonly contourHost = viewChild<ElementRef<HTMLElement>>('contourHost');

  constructor() {
    afterNextRender(() => {
      this.mountBackdrop(this.theme());
    });

    this.destroyRef.onDestroy(() => {
      this.preloadAbort?.abort();
      this.preloadAbort = undefined;
      this.contourBg?.destroy();
      this.contourBg = undefined;
    });
  }

  // Theme & Identity state
  readonly theme = signal<'light' | 'dark'>(this.readInitialTheme());
  readonly me = signal<MeResponse | null>(null);
  readonly sessionExpired = signal(false);
  private lastSessionCheckAt = Date.now();
  readonly activeWorkspace = computed(() => this.api.workspaceCompanyId());
  readonly isPublicDemoMode = computed(() => this.api.workspaceCompanyId() === 'public_demo');
  readonly canManagePublicDemo = computed(() => !!this.me()?.can_manage_public_demo);
  readonly isReadOnlyPublicDemo = computed(
    () => this.regNo().trim() === '農藥進99001' && !this.isPublicDemoMode(),
  );

  // Permit, MOA & Pulled Baselines state
  readonly regNo = signal('');
  readonly moaSnapshot = signal<RegistryLookupResponse | null>(null);
  readonly aphiaSnapshot = signal<AphiaLookupResponse | null>(null);
  readonly aphiaRefreshing = signal(false);
  readonly evalDateInput = signal('');
  readonly evalSaving = signal(false);
  readonly baselinesLoaded = signal(false);
  readonly baselineDocs = signal<DocumentSummary[]>([]);
  readonly baselinesLoading = signal(false);
  readonly baselinesError = signal<string | null>(null);

  readonly billingSummary = signal<BillingSummaryResponse | null>(null);

  // Audit Panel state (appears when audit runs)
  readonly auditReport = signal<ComplianceAuditReport | null>(null);
  readonly auditLoading = signal(false);
  readonly auditError = signal<string | null>(null);
  readonly entityAliases = signal<EntityAlias[]>([]);

  // Document Library & Sidenav state (default closed)
  readonly sidenavOpen = signal(false);
  readonly documents = signal<DocumentSummary[]>([]);
  readonly searchDocType = signal<DocType | ''>('');
  readonly searchCommonName = signal('');
  readonly searchProductCode = signal('');
  readonly filterByRegNo = signal(false);
  readonly docsLoading = signal(false);
  readonly docsError = signal<string | null>(null);

  // Active BBox Viewer state
  readonly viewerDocId = signal<string | null>(null);
  readonly viewerPage = signal(1);
  readonly viewerTotalPages = signal(1);
  readonly viewerDocLabel = signal('');
  readonly activeCitation = signal<CitationRef | null>(null);
  readonly compareCitations = signal<CitationRef[]>([]);

  readonly docLabelsById = computed<Record<string, string>>(() => {
    const labels: Record<string, string> = {};
    for (const [id, d] of this.docsById()) {
      labels[id] = `${d.filename} (${d.doc_type})`;
    }
    return labels;
  });

  readonly docsById = computed(() => {
    const map = new Map<string, DocumentSummary>();
    for (const d of this.documents()) {
      map.set(d.doc_id, d);
    }
    for (const d of this.baselineDocs()) {
      map.set(d.doc_id, d);
    }
    return map;
  });

  ngOnInit(): void {
    this.loadMe();
    this.checkPendingPaymentReturn();
    this.registerSessionFreshnessCheck();
  }

  reauthenticateSession(auto = false): void {
    if (typeof window === 'undefined') return;
    if (auto && typeof sessionStorage !== 'undefined') {
      if (sessionStorage.getItem('compliance_reauth_attempted') === '1') {
        this.sessionExpired.set(true);
        return;
      }
      sessionStorage.setItem('compliance_reauth_attempted', '1');
    } else if (typeof sessionStorage !== 'undefined') {
      sessionStorage.removeItem('compliance_reauth_attempted');
    }
    window.location.assign(this.api.getAuthLoginUrl());
  }

  logoutSession(): void {
    if (typeof window === 'undefined') return;
    if (typeof sessionStorage !== 'undefined') {
      sessionStorage.removeItem('compliance_reauth_attempted');
    }
    this.api.setWorkspaceCompanyId('default');
    window.location.assign(this.api.getAuthLogoutUrl());
  }

  private registerSessionFreshnessCheck(): void {
    if (typeof document === 'undefined' || typeof window === 'undefined') return;
    const onReturnToPage = () => {
      if (document.visibilityState !== 'visible') return;
      const now = Date.now();
      if (now - this.lastSessionCheckAt < 5 * 60 * 1000) return;
      this.lastSessionCheckAt = now;
      void this.checkSessionFreshness();
    };
    const onPageShow = (event: PageTransitionEvent) => {
      if (!event.persisted) return;
      this.lastSessionCheckAt = Date.now();
      void this.checkSessionFreshness();
    };
    document.addEventListener('visibilitychange', onReturnToPage);
    window.addEventListener('pageshow', onPageShow);
    this.destroyRef.onDestroy(() => {
      document.removeEventListener('visibilitychange', onReturnToPage);
      window.removeEventListener('pageshow', onPageShow);
    });
  }

  private async checkSessionFreshness(): Promise<void> {
    const expired = await this.api.probeAuthRedirect('/api/me');
    if (expired) {
      this.reauthenticateSession(true);
      return;
    }
    if (this.sessionExpired()) {
      this.sessionExpired.set(false);
      this.loadMe();
    }
  }

  loadMe(): void {
    this.api
      .getMe()
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe({
        next: (info) => {
          this.sessionExpired.set(false);
          if (info.authenticated && typeof sessionStorage !== 'undefined') {
            sessionStorage.removeItem('compliance_reauth_attempted');
          }
          this.me.set(info);
          this.loadDocuments();
          if (info.company_id) {
            this.loadEntityAliases();
            this.loadBillingSummary();
          }
        },
        error: (err) => {
          this.me.set(null);
          if (err?.status === 0 || err?.status === 401) {
            void this.api.probeAuthRedirect('/api/me').then((expired) => {
              if (expired) this.reauthenticateSession(true);
            });
          }
        },
      });
  }

  togglePublicDemoWorkspace(): void {
    if (!this.canManagePublicDemo()) return;
    const next = this.isPublicDemoMode() ? 'default' : 'public_demo';
    this.api.setWorkspaceCompanyId(next);
    this.baselinesLoaded.set(false);
    this.baselineDocs.set([]);
    this.moaSnapshot.set(null);
    this.aphiaSnapshot.set(null);
    this.auditReport.set(null);
    this.auditError.set(null);
    this.viewerDocId.set(null);
    this.activeCitation.set(null);
    this.compareCitations.set([]);
    this.regNo.set(next === 'public_demo' ? '農藥進99001' : '');
    this.loadMe();
  }

  tryDemoAudit(): void {
    const demoReg = '農藥進99001';
    this.regNo.set(demoReg);
    this.snackBar.open('已填入示範許可證 農藥進99001，請點選「載入基準文件」繼續體驗', '關閉', {
      duration: 4000,
    });
  }

  openJoinCompanyDialog(): void {
    const email = this.me()?.email;
    if (!email) return;
    const ref = this.dialog.open<JoinCompanyDialogComponent, JoinCompanyDialogData, AccessRequestOut | undefined>(
      JoinCompanyDialogComponent,
      {
        data: { email },
        width: '460px',
        maxWidth: '94vw',
      },
    );
    ref
      .afterClosed()
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe((created) => {
        if (!created) return;
        this.snackBar.open(`已送出加入「${created.requested_company_name}」申請`, '關閉', {
          duration: 4500,
        });
        this.loadMe();
      });
  }

  loadDocuments(): void {
    this.docsSub?.unsubscribe();
    this.docsLoading.set(true);
    this.docsError.set(null);
    this.docsSub = this.api
      .listDocuments({
        reg_no: this.filterByRegNo() ? this.regNo() || undefined : undefined,
        doc_type: this.searchDocType(),
        common_name: this.searchCommonName() || undefined,
        product_internal_code: this.searchProductCode() || undefined,
        limit: 50,
      })
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe({
        next: (docs) => {
          this.documents.set(docs);
          this.docsLoading.set(false);
        },
        error: (err) => {
          this.docsError.set(extractApiErrorMessage(err, '載入文件清單失敗'));
          this.docsLoading.set(false);
        },
      });
  }

  loadBaselines(): void {
    const target = this.regNo().trim();
    if (!target) return;

    this.baselinesLoading.set(true);
    this.baselinesError.set(null);
    this.baselinesLoaded.set(true);
    this.moaSnapshot.set(null);
    this.aphiaSnapshot.set(null);
    this.auditReport.set(null);
    this.auditError.set(null);

    this.moaSub?.unsubscribe();
    this.baselineSub?.unsubscribe();
    this.baselineSub = this.api
      .lookupRegistry(target)
      .pipe(
        catchError(() => of(null)),
        switchMap((snap) => {
          if (snap) {
            this.moaSnapshot.set(snap);
          }
          return forkJoin({
            docs: this.api.listDocuments({
              reg_no: target,
              is_active_baseline: true,
              include_shared_certs: true,
              limit: 50,
            }),
            aphia: snap
              ? this.api.lookupAphia(target).pipe(catchError(() => of(null)))
              : of(null),
          });
        }),
        takeUntilDestroyed(this.destroyRef),
      )
      .subscribe({
        next: ({ docs, aphia }) => {
          this.baselineDocs.set(docs);
          this.aphiaSnapshot.set(aphia);
          this.evalDateInput.set(aphia?.evaluation_submitted_date ?? '');
          this.baselinesLoading.set(false);
          this.preloadBaselinePages(docs);
          if (target !== '農藥進99001') {
            this.api
              .getCachedAuditReport(target)
              .pipe(
                catchError(() => of(null)),
                takeUntilDestroyed(this.destroyRef),
              )
              .subscribe((cached) => {
                if (cached) {
                  this.auditReport.set(cached);
                  this.preloadReportCitationPages(cached);
                }
              });
          }
        },
        error: (err) => {
          this.baselinesError.set(extractApiErrorMessage(err, '載入基準文件失敗'));
          this.baselinesLoading.set(false);
        },
      });
  }

  runAudit(forceRefresh = false): void {
    const target = this.regNo().trim();
    if (!target) return;
    this.auditSub?.unsubscribe();
    this.auditReport.set(null);
    this.auditLoading.set(true);
    this.auditError.set(null);
    const isReadOnlyPublicDemo = this.isReadOnlyPublicDemo();
    const audit$ = isReadOnlyPublicDemo
      ? this.api.getCachedAuditReport(target)
      : this.api.runComplianceAudit(target, forceRefresh);
    this.auditSub = audit$
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe({
        next: (report) => {
          this.auditReport.set(report);
          this.auditLoading.set(false);
          this.preloadReportCitationPages(report);
          if (!isReadOnlyPublicDemo) {
            this.loadDocuments();
            this.loadBillingSummary();
            this.promptUnconfirmedBilingualEntity(report);
          }
        },
        error: (err) => {
          this.auditError.set(
            extractApiErrorMessage(err, '合規審查失敗，請確認後端服務與 Gemini 金鑰。'),
          );
          this.auditLoading.set(false);
          if ((err as { status?: number } | null)?.status === 402) {
            this.openBillingDialog();
          }
        },
      });
  }

  onSelectCitations(citations: CitationRef[]): void {
    const byKey = new Map<string, CitationRef>();
    for (const c of citations) {
      const key = `${c.doc_id}:${c.page}`;
      const existing = byKey.get(key);
      if (existing) {
        byKey.set(key, {
          ...existing,
          extra_boxes_2d: [
            ...(existing.extra_boxes_2d ?? []),
            c.box_2d,
            ...(c.extra_boxes_2d ?? []),
          ],
          verbatim_quote: existing.verbatim_quote.includes(c.verbatim_quote)
            ? existing.verbatim_quote
            : `${existing.verbatim_quote} / ${c.verbatim_quote}`,
        });
      } else {
        byKey.set(key, c);
      }
    }
    this.compareCitations.set(Array.from(byKey.values()));
  }

  onOpenFullCitation(citation: CitationRef): void {
    const doc = this.docsById().get(citation.doc_id);
    this.compareCitations.set([]);
    this.viewerDocId.set(citation.doc_id);
    this.viewerPage.set(citation.page);
    this.viewerTotalPages.set(doc?.page_count ?? Math.max(citation.page, 1));
    this.viewerDocLabel.set(doc ? `${doc.filename} (${doc.doc_type})` : citation.doc_id);
    this.activeCitation.set(citation);
  }

  previewDocument(doc: DocumentSummary): void {
    this.compareCitations.set([]);
    this.viewerDocId.set(doc.doc_id);
    this.viewerPage.set(1);
    this.viewerTotalPages.set(doc.page_count);
    this.viewerDocLabel.set(`${doc.filename} (${doc.doc_type})`);
    this.activeCitation.set(null);
  }

  toggleBaseline(doc: DocumentSummary): void {
    if (!doc.reg_no) return;
    this.docsError.set(null);
    this.api
      .toggleBaseline(doc.doc_id, !doc.is_active_baseline)
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe({
        next: () => {
          this.loadDocuments();
          if (this.baselinesLoaded()) {
            this.loadBaselines();
          }
        },
        error: (err) => this.docsError.set(extractApiErrorMessage(err, '切換基準文件失敗')),
      });
  }

  async openUploadModal(): Promise<void> {
    const { UploadDialogComponent } = await import(
      './components/upload-dialog/upload-dialog.component'
    );
    const ref = this.dialog.open<
      UploadDialogComponent,
      UploadDialogData,
      UploadDialogResult
    >(UploadDialogComponent, {
      data: { defaultRegNo: this.regNo() },
      width: 'min(1160px, 94vw)',
      maxWidth: '94vw',
      panelClass: 'wide-upload-dialog',
    });

    ref
      .afterClosed()
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe((result) => {
        if (result && !Array.isArray(result) && result.quotaExceeded) {
          this.snackBar.open('免費 AI 額度與儲值餘額已用罄，請先儲值後再試。', '關閉', {
            duration: 6000,
          });
          this.openBillingDialog();
          return;
        }
        const results = Array.isArray(result) ? result : null;
        if (!results || results.length === 0) return;
        this.loadDocuments();
        if (this.baselinesLoaded()) {
          this.loadBaselines();
        }
        this.loadBillingSummary();
        const latest = results[results.length - 1];
        this.previewDocument(latest);
        const msg =
          results.length === 1
            ? `已上傳 ${latest.doc_id}（模型：${latest.model_used}，${latest.page_count} 頁）`
            : `已批次上傳 ${results.length} 份文件`;
        this.snackBar.open(msg, '關閉', { duration: 6000 });
      });
  }

  private preloadBaselinePages(docs: DocumentSummary[]): void {
    // Queue page 1 of every baseline doc first, then pages 2..4 so previews and Diffs hit cache immediately.
    const urls: string[] = [];
    for (const d of docs) {
      if (d.page_count >= 1) {
        urls.push(this.api.getPageImageUrl(d.doc_id, 1));
      }
    }
    for (const d of docs) {
      const cap = Math.min(d.page_count, 4);
      for (let p = 2; p <= cap; p++) {
        urls.push(this.api.getPageImageUrl(d.doc_id, p));
      }
    }
    this.enqueuePagePreload(urls, true);
  }

  private preloadReportCitationPages(report: ComplianceAuditReport): void {
    const urls: string[] = [];
    for (const item of report.checklist_items) {
      if (item.current_label_citation) {
        urls.push(
          this.api.getPageImageUrl(
            item.current_label_citation.doc_id,
            item.current_label_citation.page,
          ),
        );
      }
      for (const c of item.supporting_citations ?? []) {
        urls.push(this.api.getPageImageUrl(c.doc_id, c.page));
      }
    }
    this.enqueuePagePreload(urls, false);
  }

  private enqueuePagePreload(urls: string[], resetPrevious: boolean): void {
    if (typeof globalThis.fetch !== 'function') return;
    if (resetPrevious) {
      this.preloadAbort?.abort();
      this.preloadAbort = new AbortController();
    } else if (!this.preloadAbort || this.preloadAbort.signal.aborted) {
      this.preloadAbort = new AbortController();
    }
    const signal = this.preloadAbort.signal;
    const pending = urls
      .filter((u, idx, arr) => arr.indexOf(u) === idx && !this.preloadedPageUrls.has(u))
      .slice(0, 16);
    if (pending.length === 0) return;

    // Concurrency = 2 with priority: 'low' warms HTTP cache without contending with user clicks.
    let cursor = 0;
    const worker = async (): Promise<void> => {
      while (cursor < pending.length && !signal.aborted) {
        const url = pending[cursor++];
        this.preloadedPageUrls.add(url);
        try {
          const init = {
            credentials: 'same-origin',
            signal,
            priority: 'low',
          } as RequestInit;
          const resp = await globalThis.fetch(url, init);
          if (!resp.ok) {
            this.preloadedPageUrls.delete(url);
          }
        } catch {
          this.preloadedPageUrls.delete(url);
        }
      }
    };
    void Promise.all([worker(), worker()]);
  }

  private loadEntityAliases(): void {
    this.api
      .listEntityAliases()
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe({
        next: (aliases) => this.entityAliases.set(aliases),
        error: () => {
          // Non-fatal on initial load
        },
      });
  }

  loadBillingSummary(): void {
    this.api
      .getBillingSummary()
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe({
        next: (summary) => this.billingSummary.set(summary),
        error: () => {
          // Non-fatal when unauthenticated or un-allowlisted
        },
      });
  }

  async openBillingDialog(): Promise<void> {
    const { BillingDialogComponent } = await import(
      './components/billing-dialog/billing-dialog.component'
    );
    const ref = this.dialog.open<BillingDialogComponent, BillingDialogData, void>(
      BillingDialogComponent,
      {
        data: { summary: this.billingSummary() },
        width: 'min(720px, 94vw)',
        maxWidth: '94vw',
      },
    );
    ref
      .afterClosed()
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe(() => this.loadBillingSummary());
  }

  private checkPendingPaymentReturn(): void {
    if (typeof window === 'undefined') return;
    const params = new URLSearchParams(window.location.search);
    if (params.get('payment') !== 'pending') return;
    let attempts = 0;
    const timer = globalThis.setInterval(() => {
      attempts += 1;
      this.loadBillingSummary();
      if (attempts >= 7) {
        globalThis.clearInterval(timer);
        const url = new URL(window.location.href);
        url.searchParams.delete('payment');
        window.history.replaceState({}, '', url.toString());
      }
    }, 2000);
    this.destroyRef.onDestroy(() => globalThis.clearInterval(timer));
  }

  private promptUnconfirmedBilingualEntity(
    report: ComplianceAuditReport,
    startIndex = 0,
  ): void {
    const cjkRe = /[\u4e00-\u9fff]/;
    const latinRe = /[A-Za-z]/;
    const existing = this.entityAliases();

    for (let idx = startIndex; idx < report.checklist_items.length; idx++) {
      const item = report.checklist_items[idx];
      if (item.category !== 'entity_contact_update') continue;
      const a = item.current_label_value.trim();
      const b = item.recommended_new_value.trim();
      if (!a || !b) continue;

      let zhName = '';
      let enName = '';
      if (cjkRe.test(a) && latinRe.test(b) && !cjkRe.test(b)) {
        zhName = a;
        enName = b;
      } else if (cjkRe.test(b) && latinRe.test(a) && !cjkRe.test(a)) {
        zhName = b;
        enName = a;
      } else {
        continue;
      }

      const alreadyRecorded = existing.some(
        (al) =>
          al.zh_name.toLowerCase() === zhName.toLowerCase() &&
          al.en_name.toLowerCase() === enName.toLowerCase(),
      );
      if (alreadyRecorded) continue;

      const ref = this.dialog.open<EntityAliasDialogComponent, EntityAliasDialogData, boolean>(
        EntityAliasDialogComponent,
        {
          data: { zhName, enName },
          width: '480px',
          maxWidth: '94vw',
        },
      );
      ref
        .afterClosed()
        .pipe(takeUntilDestroyed(this.destroyRef))
        .subscribe((confirmed) => {
          if (confirmed === undefined) return;
          this.api
            .upsertEntityAlias(zhName, enName, confirmed)
            .pipe(takeUntilDestroyed(this.destroyRef))
            .subscribe({
              next: (saved) => {
                this.entityAliases.update((list) => [saved, ...list]);
                if (confirmed) {
                  this.runAudit();
                } else {
                  this.promptUnconfirmedBilingualEntity(report, idx + 1);
                }
              },
            });
        });
      break;
    }
  }

  refreshAphia(): void {
    const target = this.regNo().trim();
    if (!target || this.aphiaRefreshing()) return;
    this.aphiaRefreshing.set(true);
    this.api
      .lookupAphia(target, true)
      .pipe(
        catchError(() => of(null)),
        takeUntilDestroyed(this.destroyRef),
      )
      .subscribe((aphia) => {
        if (aphia) {
          this.aphiaSnapshot.set(aphia);
          this.evalDateInput.set(aphia.evaluation_submitted_date ?? '');
        }
        this.aphiaRefreshing.set(false);
      });
  }

  saveEvaluationDate(): void {
    const target = this.regNo().trim();
    const dateVal = this.evalDateInput().trim();
    if (!target || !dateVal || this.evalSaving()) return;
    this.evalSaving.set(true);
    this.api
      .saveAphiaEvaluation(target, dateVal)
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe({
        next: (saved) => {
          this.aphiaSnapshot.update((cur) =>
            cur ? { ...cur, evaluation_submitted_date: saved.submitted_date } : cur,
          );
          this.evalSaving.set(false);
          this.snackBar.open(`已儲存 ${saved.common_name} 評估送件日：${saved.submitted_date}`, '關閉', {
            duration: 4000,
          });
        },
        error: (err) => {
          this.evalSaving.set(false);
          this.snackBar.open(extractApiErrorMessage(err, '儲存評估送件日失敗'), '關閉', {
            duration: 5000,
          });
        },
      });
  }

  toggleTheme(): void {
    const next = this.theme() === 'light' ? 'dark' : 'light';
    this.theme.set(next);
    this.applyTheme(next);
    this.mountBackdrop(next);
  }

  private mountBackdrop(mode: 'light' | 'dark'): void {
    this.contourBg?.destroy();
    this.contourBg = undefined;
    const host = this.contourHost()?.nativeElement;
    if (!host) return;
    if (mode === 'light') {
      this.contourBg = background(host, {
        preset: fluid,
        palette: '#ff7a59',
        speed: 1,
        cellSize: 7,
        opacity: 0.7,
        lazy: false,
      });
      return;
    }
    this.contourBg = background(host, {
      preset: contour,
      palette: '#5ec2d8',
      accent: '#1b6c80',
      cellSize: 15,
      charset: ' ⠁⠃⠇⡇⣇⣧⣷⣿',
      cursor: 'fluid',
      opacity: 0.6,
      lazy: false,
    });
  }

  private readInitialTheme(): 'light' | 'dark' {
    try {
      const saved = globalThis.localStorage?.getItem('compliance_theme');
      const initial = saved === 'dark' ? 'dark' : 'light';
      this.applyTheme(initial);
      return initial;
    } catch {
      return 'light';
    }
  }

  private applyTheme(mode: 'light' | 'dark'): void {
    if (typeof document !== 'undefined') {
      document.documentElement.setAttribute('data-theme', mode);
    }
    try {
      globalThis.localStorage?.setItem('compliance_theme', mode);
    } catch {
      // Ignore storage errors in restricted contexts.
    }
  }
}
