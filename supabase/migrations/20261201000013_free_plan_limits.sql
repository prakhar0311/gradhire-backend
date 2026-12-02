-- =====================================================
-- Saved-resume limits: free 2 + 6, premium 4 + 10
-- =====================================================
-- Push this when the Premium app version is released (not before): the
-- previous app version reads these limits and can't offer Premium.
-- Resumes already saved are kept; only new saves above the limit are
-- refused. Change the numbers any time in Table editor > resume_limits.

update public.resume_limits
set max_originals = 2, max_versions = 6
where plan = 'free';

update public.resume_limits
set max_originals = 4, max_versions = 10
where plan = 'premium';
