"""Code administration; register only on the local Unix socket."""
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from .audit import AuditLogger
from .rpc import RpcError, APP_ERR_NOT_FOUND
from .store.otp import OtpRepo
from .timeutil import utc_now


class Params(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Generate(Params):
    count: StrictInt = Field(default=1, ge=1, le=100)
    uses: StrictInt = Field(default=30, ge=1, le=10000)
    ttl_seconds: StrictInt = Field(default=86400, ge=1, le=31536000)
    label: StrictStr = Field(default='', max_length=100)


class Revoke(Params):
    id: StrictInt = Field(ge=1)


def register_otp(dispatcher, db):
    repo, audit = OtpRepo(db), AuditLogger(db)

    def generate(params):
        p = Generate.model_validate(params)
        with db.transaction():
            codes = repo.generate(**p.model_dump(), now=utc_now())
            audit.write(actor='user', action='otp.generated', target='codes', args={'count': p.count}, result='ok')
        return {'codes': codes}

    def listing(params):
        Params.model_validate(params)
        return repo.list(now=utc_now())

    def status(params):
        items = listing(params)
        active = [x for x in items if x['status'] in ('unused', 'active')]
        return {'codes': len(active), 'remaining_uses': sum(x['max_uses'] - x['used_count'] for x in active)}

    def revoke(params):
        p = Revoke.model_validate(params)
        with db.transaction():
            if not repo.revoke(p.id, now=utc_now()):
                raise RpcError(APP_ERR_NOT_FOUND, 'Code not found or already revoked')
            audit.write(actor='user', action='otp.revoked', target=str(p.id), result='ok')
        return {'revoked': True}

    for name, fn in (('otp.generate', generate), ('otp.list', listing), ('otp.status', status), ('otp.revoke', revoke)):
        dispatcher.register(name, fn)
