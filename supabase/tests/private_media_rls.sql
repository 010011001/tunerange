insert into auth.users(id) values ('11111111-1111-4111-8111-111111111111'),('22222222-2222-4222-8222-222222222222');
insert into public.songs(id,user_id,title,status) values ('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa','11111111-1111-4111-8111-111111111111','A','ready'),('bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb','22222222-2222-4222-8222-222222222222','B','ready');
insert into public.transpositions(id,song_id,user_id,semitones,drums,vocals) values ('cccccccc-cccc-4ccc-8ccc-cccccccccccc','aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa','11111111-1111-4111-8111-111111111111',2,'on','on');
do $$ begin
  begin insert into public.transpositions(id,song_id,user_id,semitones,drums,vocals) values ('dddddddd-dddd-4ddd-8ddd-dddddddddddd','aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa','22222222-2222-4222-8222-222222222222',3,'on','on');raise exception 'Cross-tenant FK did not reject';exception when foreign_key_violation then null;end;
end $$;
set role authenticated; select set_config('request.jwt.claim.sub','11111111-1111-4111-8111-111111111111',false);
do $$ begin
 if (select count(*) from public.songs) <> 1 or (select count(*) from public.transpositions) <> 1 then raise exception 'RLS failed'; end if;
 if has_table_privilege('authenticated','public.media_objects','SELECT') or has_table_privilege('authenticated','public.songs','INSERT') then raise exception 'Grants failed'; end if;
end $$;
select set_config('request.jwt.claim.sub','22222222-2222-4222-8222-222222222222',false);
do $$ begin if (select count(*) from public.songs) <>1 or (select count(*) from public.transpositions)<>0 then raise exception 'RLS failed'; end if; end $$;
reset role;
select count(*) as secured_tables from pg_class c join pg_namespace n on n.oid=c.relnamespace where n.nspname='public' and c.relrowsecurity and c.relname in ('songs','transpositions','media_objects','processing_jobs','daily_usage');
