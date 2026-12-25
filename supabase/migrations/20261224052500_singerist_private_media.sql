-- Cloud metadata target for Singerist, using the same UUIDs as the local processing ledger.
-- Backend grants and synchronization are a separate reviewed step. No client writes.
begin;
set local lock_timeout='5s';
create table public.songs (
  id uuid primary key, user_id uuid not null references auth.users(id) on delete cascade,
  title text not null check(length(title) between 1 and 200),
  source_kind text not null default 'upload' check(source_kind='upload'),
  duration_seconds numeric check(duration_seconds is null or duration_seconds > 0 and duration_seconds <= 600),
  detected_key text check(detected_key is null or length(detected_key)<=24),
  status text not null check(status in ('pending','running','ready','failed','expired','deleted')),
  created_at timestamptz not null default now(), unique(id,user_id)
);
create index singerist_songs_owner_idx on public.songs(user_id,created_at desc);
create table public.transpositions (
  id uuid primary key, song_id uuid not null,user_id uuid not null,
  semitones integer not null check(semitones between -11 and 11),
  drums text not null check(drums in ('on','off')),vocals text not null check(vocals in ('on','off')),
  created_at timestamptz not null default now(),
  foreign key(song_id,user_id) references public.songs(id,user_id) on delete cascade,
  unique(id,song_id,user_id),unique(song_id,semitones,drums,vocals)
);
create index singerist_transpositions_owner_idx on public.transpositions(user_id);
create table public.media_objects (
  id uuid primary key,song_id uuid not null,user_id uuid not null,transposition_id uuid,
  object_key text not null unique, size_bytes bigint not null check(size_bytes between 1 and 52428800),
  sha256 text check(sha256 is null or sha256 ~ '^[0-9a-f]{64}$'),
  state text not null check(state in ('staged','ready','delete_pending','deleted')),
  created_at timestamptz not null default now(),expires_at timestamptz not null,
  foreign key(song_id,user_id) references public.songs(id,user_id) on delete cascade,
  foreign key(transposition_id,song_id,user_id) references public.transpositions(id,song_id,user_id) on delete cascade,
  check(object_key like 'singerist-private/v1/' || user_id::text || '/' || song_id::text || '/' || id::text || '.%'),
  check(expires_at > created_at and expires_at <= created_at + interval '48 hours')
);
create index singerist_media_expiry_idx on public.media_objects(state,expires_at);
create unique index singerist_media_original_idx on public.media_objects(song_id) where transposition_id is null and state in ('staged','ready');
create unique index singerist_media_variant_idx on public.media_objects(transposition_id) where transposition_id is not null and state in ('staged','ready');
create table public.processing_jobs (
  id uuid primary key,song_id uuid not null,user_id uuid not null,transposition_id uuid,
  request_id uuid not null,kind text not null check(kind in ('import','render')),
  status text not null check(status in ('reserved','queued','running','done','failed')),
  safe_error text check(safe_error is null or length(safe_error)<=200),
  created_at timestamptz not null default now(),updated_at timestamptz not null default now(),
  foreign key(song_id,user_id) references public.songs(id,user_id) on delete cascade,
  foreign key(transposition_id,song_id,user_id) references public.transpositions(id,song_id,user_id) on delete cascade,
  unique(user_id,request_id),check ((kind='import' and transposition_id is null) or (kind='render' and transposition_id is not null))
);
create unique index singerist_one_active_job_idx on public.processing_jobs(user_id) where status in ('reserved','queued','running');
create index singerist_job_queue_idx on public.processing_jobs(status,created_at);
create table public.daily_usage (
  user_id uuid not null references auth.users(id) on delete cascade,
  utc_date date not null,imports_used integer not null default 0 check(imports_used>=0),
  renders_used integer not null default 0 check(renders_used>=0),primary key(user_id,utc_date)
);
-- Object keys and checksums are backend-only. Never expose them in the Data API.
alter table public.songs enable row level security;
alter table public.transpositions enable row level security;
alter table public.media_objects enable row level security;
alter table public.processing_jobs enable row level security;
alter table public.daily_usage enable row level security;
revoke all on public.songs,public.transpositions,public.media_objects,public.processing_jobs,public.daily_usage from public,anon,authenticated;
grant select on public.songs,public.transpositions,public.processing_jobs,public.daily_usage to authenticated;
create policy singerist_songs_own on public.songs for select to authenticated using ((select auth.uid())=user_id and status<>'deleted');
create policy singerist_transpositions_own on public.transpositions for select to authenticated using ((select auth.uid())=user_id);
create policy singerist_jobs_own on public.processing_jobs for select to authenticated using ((select auth.uid())=user_id);
create policy singerist_usage_own on public.daily_usage for select to authenticated using ((select auth.uid())=user_id);
commit;
