-- 0068: allow the ML Five-Page Scan's job types.
--
-- The ML Five-Page Scan (app/ml_five_page) is a separate copy of the 5-page agent. Its jobs are the original five-page jobs under their own names, so the
-- worker runs them with the copy's code: mlfive_scan, mlfive_analyze, mlfive_render_reports, mlfive_consent_webhook, mlfive_consent_api_chain.
-- Additive: widening a CHECK cannot invalidate a row that already satisfies it. Same pattern as 0044 and 0051.
alter table agent_jobs
    drop constraint if exists agent_jobs_job_type_check;

alter table agent_jobs
    add constraint agent_jobs_job_type_check
    check (job_type in (
        'scan', 'analyze', 'ropa_discovery', 'ropa_evidence_analysis', 'dsr_search', 'dsr_execute',
        'incident_analysis', 'regwatch_collect', 'regwatch_assess',
        'consent_api_chain', 'consent_webhook',
        'purpose_assessment',
        'render_reports',
        'enterprise_scan',
        'mlfive_scan', 'mlfive_analyze', 'mlfive_render_reports', 'mlfive_consent_webhook', 'mlfive_consent_api_chain'
    ));
