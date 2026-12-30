-- Local media cache metadata. The processing machine stores media in a shared
-- content-addressed cache; Supabase mirrors relative cache keys, never
-- absolute filesystem paths. R2 keys are only legacy/temporary transfer data.
begin;
set local lock_timeout='5s';

-- Private imports may also come from a single YouTube link.
alter table public.songs drop constraint if exists songs_source_kind_check;
alter table public.songs
  add constraint songs_source_kind_check check(source_kind in ('upload','url'));

alter table public.media_objects add column if not exists cache_key text;
alter table public.media_objects add column if not exists last_used_at timestamptz;
alter table public.media_objects alter column object_key drop not null;

-- The old constraint required an R2 object key. Local cache rows instead
-- carry a validated relative cache key such as originals/ab/<sha>.mp3.
alter table public.media_objects drop constraint if exists media_objects_check;
alter table public.media_objects
  add constraint media_objects_cache_key_check check (
    cache_key is null or (
      length(cache_key) between 1 and 512
      and cache_key ~ '^(originals|variants|analysis)/[a-z0-9._+/-]+$'
      and cache_key not like '%..%'
      and cache_key not like '/%'
    )
  );
create index if not exists singerist_media_cache_key_idx
  on public.media_objects(cache_key) where cache_key is not null;

commit;
