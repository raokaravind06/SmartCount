"""Configuration comes only from Azure environment settings; no runtime files."""
import os, re
from urllib.parse import urlsplit
from dataclasses import dataclass

def https_url(value, name, origin=False):
    p = urlsplit(value)
    if p.scheme != 'https' or not p.hostname or p.username or p.password or p.fragment or (origin and (p.path not in ('','/') or p.query)):
        raise ValueError(f'{name} must be a valid HTTPS URL')
    return value.rstrip('/') if origin else value

@dataclass(frozen=True)
class Config:
    public_origin: str
    authorize_url: str
    token_url: str
    client_id: str
    client_secret: str
    identity_url: str
    tenant: str
    role: str
    warehouse: str
    wms_base: str
    submit_url: str
    scope: str = ''
    pkce: bool = True
    revoke_url: str = ''
    portal_origin: str = ''
    allow_all_authenticated: bool = False

    @property
    def redirect_uri(self):
        return self.public_origin + '/auth/callback'

    @classmethod
    def from_env(cls):
        def get(name):
            v = os.getenv(name,'').strip()
            if not v: raise ValueError(f'Missing setting {name}')
            return v
        def url(name, origin=False):
            return https_url(get(name),name,origin)
        wh=get('WMS_WAREHOUSE')
        if not re.fullmatch('[A-Za-z0-9_-]{1,48}',wh): raise ValueError('Invalid WMS_WAREHOUSE')
        revoke=os.getenv('INFOR_REVOKE_URL','').strip()
        portal=os.getenv('INFOR_PORTAL_ORIGIN','').strip()
        allow_all_raw=os.getenv('INFOR_ALLOW_ALL_AUTHENTICATED','false').strip().lower()
        if allow_all_raw not in ('true','false'):
            raise ValueError('Invalid INFOR_ALLOW_ALL_AUTHENTICATED; use true or false')
        allow_all=allow_all_raw=='true'
        role='' if allow_all else get('INFOR_OPERATOR_ROLE')
        return cls(url('SMARTCOUNT_ORIGIN',True),url('INFOR_AUTHORIZE_URL'),url('INFOR_TOKEN_URL'),
                   get('INFOR_CLIENT_ID'),get('INFOR_CLIENT_SECRET'),url('INFOR_IDENTITY_URL'),
                   get('INFOR_TENANT'),role,wh,url('WMS_BASE_URL').rstrip('/'),
                   url('WMS_RESULT_URL'),os.getenv('INFOR_SCOPE','').strip(),os.getenv('INFOR_PKCE','true').lower()=='true',
                   https_url(revoke,'INFOR_REVOKE_URL') if revoke else '',
                   https_url(portal,'INFOR_PORTAL_ORIGIN',True) if portal else '',allow_all)
