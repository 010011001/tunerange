-- Restricted backend role, initially NOLOGIN. Owner sets its password separately.
begin;
set local lock_timeout='5s';
create role singerist_worker nologin nosuperuser nocreatedb nocreaterole noinherit noreplication nobypassrls connection limit 3;
grant usage on schema public to singerist_worker;
grant select on public.plans,public.account_entitlements to singerist_worker;
grant select,insert,update on public.songs,public.transpositions,public.media_objects,public.processing_jobs,public.daily_usage to singerist_worker;
create policy singerist_worker_plans on public.plans for select to singerist_worker using (true);
create policy singerist_worker_accounts on public.account_entitlements for select to singerist_worker using (true);
create policy singerist_worker_songs on public.songs for all to singerist_worker using(true) with check(true);
create policy singerist_worker_transpositions on public.transpositions for all to singerist_worker using(true) with check(true);
create policy singerist_worker_media on public.media_objects for all to singerist_worker using(true) with check(true);
create policy singerist_worker_jobs on public.processing_jobs for all to singerist_worker using(true) with check(true);
create policy singerist_worker_usage on public.daily_usage for all to singerist_worker using(true) with check(true);
commit;
