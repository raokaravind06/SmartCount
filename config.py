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
    read_only: bool = True
    warehouses: tuple[str,...] = ()
    matched_only: bool = True
    operator_selection: bool = False
    warehouse_api_prefix: str = ''
    direct_pilot: bool = False
    completed_task_status: str = ''

    @property
    def allowed_warehouses(self):
        return self.warehouses or (self.warehouse,)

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
        codes=os.getenv('WMS_WAREHOUSES','').strip()
        warehouses=tuple(v.strip() for v in codes.split(',')) if codes else (get('WMS_WAREHOUSE'),)
        if (not 1<=len(warehouses)<=50 or any(not re.fullmatch('[A-Za-z0-9_-]{1,48}',v) for v in warehouses)
                or len({v.lower() for v in warehouses})!=len(warehouses)):
            raise ValueError('Invalid or duplicate warehouse codes')
        wh=warehouses[0]
        warehouse_api_prefix=os.getenv('WMS_WAREHOUSE_API_PREFIX','').strip()
        if warehouse_api_prefix and not re.fullmatch(r'[A-Za-z0-9_-]{0,127}_',warehouse_api_prefix):
            raise ValueError('Invalid WMS_WAREHOUSE_API_PREFIX; use a database-name prefix ending in underscore')
        read_only_raw=os.getenv('SMARTCOUNT_READ_ONLY','true').strip().lower()
        if read_only_raw not in ('true','false'):
            raise ValueError('Invalid SMARTCOUNT_READ_ONLY; use true or false')
        read_only=read_only_raw=='true'
        operator_mode_raw=os.getenv('SMARTCOUNT_OPERATOR_SELECTION','false').strip().lower()
        if operator_mode_raw not in ('true','false'):
            raise ValueError('Invalid SMARTCOUNT_OPERATOR_SELECTION; use true or false')
        operator_selection=operator_mode_raw=='true'
        direct_raw=os.getenv('SMARTCOUNT_DIRECT_WMS_PILOT','false').strip().lower()
        if direct_raw not in ('true','false'):
            raise ValueError('Invalid SMARTCOUNT_DIRECT_WMS_PILOT; use true or false')
        direct_pilot=direct_raw=='true'
        if operator_selection and not read_only and not direct_pilot:
            raise ValueError('SMARTCOUNT_OPERATOR_SELECTION requires SMARTCOUNT_READ_ONLY=true')
        matched_only_raw=os.getenv('SMARTCOUNT_MATCHED_ONLY','true').strip().lower()
        if matched_only_raw not in ('true','false'):
            raise ValueError('Invalid SMARTCOUNT_MATCHED_ONLY; use true or false')
        matched_only=matched_only_raw=='true'
        completed_task_status=os.getenv('WMS_COMPLETED_TASK_STATUS','').strip()
        if direct_pilot and not read_only:
            if not matched_only:
                raise ValueError('Direct WMS pilot requires SMARTCOUNT_MATCHED_ONLY=true')
            if completed_task_status and (not re.fullmatch(r'[A-Za-z0-9_-]{1,16}',completed_task_status) or completed_task_status in ('0','1')):
                raise ValueError('Invalid WMS_COMPLETED_TASK_STATUS')
        submit_url='' if read_only or direct_pilot else url('WMS_RESULT_URL')
        revoke=os.getenv('INFOR_REVOKE_URL','').strip()
        portal=os.getenv('INFOR_PORTAL_ORIGIN','').strip()
        allow_all_raw=os.getenv('INFOR_ALLOW_ALL_AUTHENTICATED','false').strip().lower()
        if allow_all_raw not in ('true','false'):
            raise ValueError('Invalid INFOR_ALLOW_ALL_AUTHENTICATED; use true or false')
        allow_all=allow_all_raw=='true'
        if direct_pilot and not read_only and operator_selection and not allow_all:
            raise ValueError('Direct label pilot requires INFOR_ALLOW_ALL_AUTHENTICATED=true')
        role='' if allow_all or operator_selection else get('INFOR_OPERATOR_ROLE')
        return cls(url('SMARTCOUNT_ORIGIN',True),url('INFOR_AUTHORIZE_URL'),url('INFOR_TOKEN_URL'),
                   get('INFOR_CLIENT_ID'),get('INFOR_CLIENT_SECRET'),'' if operator_selection else url('INFOR_IDENTITY_URL'),
                   get('INFOR_TENANT'),role,wh,url('WMS_BASE_URL').rstrip('/'),
                   submit_url,os.getenv('INFOR_SCOPE','').strip(),os.getenv('INFOR_PKCE','true').lower()=='true',
                   https_url(revoke,'INFOR_REVOKE_URL') if revoke else '',
                   https_url(portal,'INFOR_PORTAL_ORIGIN',True) if portal else '',allow_all,read_only,warehouses,matched_only,operator_selection,warehouse_api_prefix,direct_pilot,completed_task_status)
