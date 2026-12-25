-- Singerist Phase 1: identity, entitlement configuration and acknowledgements.
-- Run only in the dedicated Singerist Supabase project.
begin;
set local lock_timeout = '5s';

create table public.plans (
  id text primary key check (id ~ '^[a-z][a-z0-9_]{1,31}$'),
  name text not null check (char_length(name) between 1 and 80),
  daily_imports integer not null check (daily_imports >= 0),
  daily_renders integer not null check (daily_renders >= 0),
  max_active_jobs integer not null check (max_active_jobs between 1 and 20),
  max_duration_seconds integer not null check (max_duration_seconds > 0),
  max_upload_bytes bigint not null check (max_upload_bytes > 0),
  media_retention_hours integer not null check (media_retention_hours > 0)
);
insert into public.plans values ('free','Free',3,6,1,600,52428800,48);

create table public.profiles (
  user_id uuid primary key references auth.users(id) on delete cascade,
  display_name text check (char_length(display_name) between 1 and 120),
  avatar_url text check (avatar_url is null or (char_length(avatar_url) <= 2048 and avatar_url like 'https://lh3.googleusercontent.com/%')),
  preferred_key text check (preferred_key is null or char_length(preferred_key) between 1 and 24),
  created_at timestamptz not null default now(),
  last_sign_in_at timestamptz
);

create table public.account_entitlements (
  user_id uuid primary key references auth.users(id) on delete cascade,
  plan_id text not null default 'free' references public.plans(id) on delete restrict,
  status text not null default 'active' check (status in ('active','suspended','pending_deletion')),
  created_at timestamptz not null default now()
);
create index account_entitlements_plan_idx on public.account_entitlements(plan_id);

create table public.consent_events (
  id bigint generated always as identity primary key,
  user_id uuid not null references auth.users(id) on delete cascade,
  document_type text not null check (document_type in ('privacy','terms')),
  document_version text not null check (char_length(document_version) between 1 and 64),
  acknowledged_at timestamptz not null default now(),
  unique(user_id, document_type, document_version)
);

alter table public.plans enable row level security;
alter table public.profiles enable row level security;
alter table public.account_entitlements enable row level security;
alter table public.consent_events enable row level security;

revoke all on public.plans, public.profiles, public.account_entitlements, public.consent_events from public, anon, authenticated;
grant select on public.plans, public.profiles, public.account_entitlements, public.consent_events to authenticated;
create policy plans_read on public.plans for select to authenticated using (true);
create policy profiles_own_read on public.profiles for select to authenticated using ((select auth.uid()) = user_id);
create policy entitlements_own_read on public.account_entitlements for select to authenticated using ((select auth.uid()) = user_id);
create policy consent_own_read on public.consent_events for select to authenticated using ((select auth.uid()) = user_id);

-- Only the trusted Auth database trigger provisions a profile or entitlement.
-- Do not use user-editable metadata for account status or plan decisions.
create function public.singerist_provision_user() returns trigger
language plpgsql security definer set search_path = ''
as $$
begin
  insert into public.profiles(user_id,display_name,avatar_url,created_at,last_sign_in_at)
  values (new.id, nullif(left(btrim(coalesce(new.raw_user_meta_data->>'full_name', new.raw_user_meta_data->>'name', '')),120),''),
    case when new.raw_user_meta_data->>'avatar_url' like 'https://lh3.googleusercontent.com/%'
         and char_length(new.raw_user_meta_data->>'avatar_url') <= 2048 then new.raw_user_meta_data->>'avatar_url' end,
    coalesce(new.created_at,now()),new.last_sign_in_at)
  on conflict(user_id) do update set last_sign_in_at = greatest(public.profiles.last_sign_in_at, excluded.last_sign_in_at);
  insert into public.account_entitlements(user_id) values (new.id) on conflict(user_id) do nothing;
  return new;
end;
$$;
revoke all on function public.singerist_provision_user() from public, anon, authenticated;
create trigger singerist_user_created after insert on auth.users
for each row execute function public.singerist_provision_user();
create trigger singerist_user_signed_in after update of last_sign_in_at on auth.users
for each row when (old.last_sign_in_at is distinct from new.last_sign_in_at)
execute function public.singerist_provision_user();

-- Backfill existing accounts; never overwrite existing profile or plan data.
insert into public.profiles(user_id,display_name,avatar_url,created_at,last_sign_in_at)
select id, nullif(left(btrim(coalesce(raw_user_meta_data->>'full_name',raw_user_meta_data->>'name','')),120),''),
  case when raw_user_meta_data->>'avatar_url' like 'https://lh3.googleusercontent.com/%'
       and char_length(raw_user_meta_data->>'avatar_url') <= 2048 then raw_user_meta_data->>'avatar_url' end,
  coalesce(created_at,now()),last_sign_in_at
from auth.users on conflict(user_id) do nothing;
insert into public.account_entitlements(user_id)
select id from auth.users on conflict(user_id) do nothing;

-- No consent is fabricated at signup; actual user acknowledgements will be recorded later.
commit;
