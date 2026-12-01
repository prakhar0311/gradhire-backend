-- =====================================================
-- Free plan: 1 saved resume and 3 tailored versions
-- =====================================================
-- Push this when the Premium app version is released (not before): the
-- previous app version reads these limits and can't offer Premium.
-- Resumes already saved are kept; only new saves above the limit are
-- refused. Change the numbers any time in Table editor > resume_limits.

update public.resume_limits
set max_originals = 1, max_versions = 3
where plan = 'free';
