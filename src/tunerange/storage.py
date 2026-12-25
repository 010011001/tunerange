"""Private Cloudflare R2 object storage. No public bucket URL or user-supplied key."""
from __future__ import annotations
import hashlib
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID, uuid4
from dotenv import dotenv_values

PREFIX = 'singerist-private/v1/'
MAX_MEDIA_BYTES = 50 * 1024 * 1024
RETENTION_SECONDS = 48 * 3600
URL_SECONDS = 300

class StorageError(RuntimeError):
    pass

@dataclass(frozen=True)
class R2Config:
    endpoint: str = ''
    bucket: str = ''
    access_key: str = field(default='', repr=False)
    secret_key: str = field(default='', repr=False)
    @property
    def ready(self):
        return bool(re.fullmatch(r'https://[0-9a-f]{32}\.r2\.cloudflarestorage\.com', self.endpoint) and
                    re.fullmatch(r'[a-z0-9][a-z0-9-]{1,61}[a-z0-9]', self.bucket) and self.access_key and self.secret_key)
    @classmethod
    def load(cls):
        path = Path(__file__).resolve().parents[2]/'.env'
        env = dotenv_values(path, interpolate=False) if path.is_file() else {}
        def val(k): return os.environ.get(k,env.get(k) or '')
        return cls(val('R2_ENDPOINT_URL').rstrip('/'), val('R2_BUCKET_NAME'),val('R2_ACCESS_KEY_ID'),val('R2_SECRET_ACCESS_KEY'))

def object_key(user_id, song_id, object_id, suffix):
    if suffix not in {'mp3','wav','m4a','flac','bin'}: raise ValueError('Unsupported object format')
    return PREFIX + '/'.join(str(UUID(str(v))) for v in (user_id,song_id,object_id)) + '.' + suffix

def validate_key(key):
    if not isinstance(key,str) or not key.startswith(PREFIX): raise StorageError('Invalid private media key')
    try:
        a,b,c = key[len(PREFIX):].split('/')
        ident,suffix=c.rsplit('.',1)
        if object_key(a,b,ident,suffix)!=key: raise ValueError()
    except (ValueError,TypeError,AttributeError): raise StorageError('Invalid private media key') from None
    return key

def digest_file(path):
    with Path(path).open('rb') as f: return hashlib.file_digest(f,'sha256').hexdigest()

class R2Store:
    def __init__(self, config: R2Config, client=None):
        if not config.ready: raise StorageError('Private storage is not configured')
        self.config=config
        if client is None:
            import boto3
            from botocore.config import Config
            client=boto3.client('s3', endpoint_url=config.endpoint, region_name='auto',
                    aws_access_key_id=config.access_key, aws_secret_access_key=config.secret_key,
                    config=Config(signature_version='s3v4',s3={'addressing_style':'path'},connect_timeout=10,read_timeout=60,
                                  retries={'max_attempts':2,'mode':'standard'},request_checksum_calculation='when_required',response_checksum_validation='when_required'))
        self.client=client
    def put(self,key,path,content_type):
        key=validate_key(key); path=Path(path); size=path.stat().st_size
        if not 0 < size <= MAX_MEDIA_BYTES: raise StorageError('Media size exceeds storage limit')
        digest=digest_file(path)
        try:
            with path.open('rb') as body:
                self.client.put_object(Bucket=self.config.bucket,Key=key,Body=body,ContentLength=size,ContentType=content_type,
                         CacheControl='private, no-store',Metadata={'sha256':digest})
            head=self.client.head_object(Bucket=self.config.bucket,Key=key)
            if head['ContentLength']!=size or head.get('Metadata',{}).get('sha256')!=digest: raise StorageError('Stored media verification failed')
        except Exception as exc:
            # Never disclose endpoint/signatures/credentials from an SDK error.
            raise StorageError('Could not safely store private media') from None
        return size,digest
    def get_url(self,key,expires_at):
        key=validate_key(key); seconds=min(URL_SECONDS,int(expires_at-time.time()))
        if seconds < 1: raise StorageError('Private media has expired')
        try: return self.client.generate_presigned_url('get_object',Params={'Bucket':self.config.bucket,'Key':key},ExpiresIn=seconds,HttpMethod='GET')
        except Exception: raise StorageError('Could not authorize media access') from None
    def download(self,key,path,expected_bytes,expected_digest):
        key=validate_key(key); path=Path(path)
        if not 0<expected_bytes<=MAX_MEDIA_BYTES: raise StorageError('Invalid stored media length')
        try:
            response=self.client.get_object(Bucket=self.config.bucket,Key=key)
            body=response['Body']; count=0; dig=hashlib.sha256()
            try:
                with path.open('xb') as f:
                    for chunk in body.iter_chunks(chunk_size=256*1024):
                        count+=len(chunk)
                        if count>expected_bytes: raise StorageError('Unexpected media length')
                        dig.update(chunk); f.write(chunk)
            finally: body.close()
            if count!=expected_bytes or dig.hexdigest()!=expected_digest: raise StorageError('Stored media verification failed')
        except Exception:
            path.unlink(missing_ok=True);raise StorageError('Could not retrieve verified private media') from None
    def delete(self,key):
        key=validate_key(key)
        try: self.client.delete_object(Bucket=self.config.bucket,Key=key)
        except Exception: raise StorageError('Could not remove private media') from None
