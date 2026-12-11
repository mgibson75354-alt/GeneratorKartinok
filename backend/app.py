"""MAX Image Generator. Private YDB financial ledger, S3 media, ProxyAPI images."""
from __future__ import annotations
import os
import json
import uuid
from functools import lru_cache
from io import BytesIO
from datetime import datetime, timezone
import logging
from typing import Literal
from fastapi import FastAPI, Body, Depends, Header, HTTPException, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator
from . import auth, config, provider, topup_reminders
from .storage import Store,Conflict
from .images import Images,image_type
from .admin_topups import AdminTopups

app=FastAPI(title='ИИ-ГенераторКартинок API',docs_url=None,redoc_url=None)
origin=os.getenv('FRONTEND_ORIGIN','').rstrip('/')
app.add_middleware(CORSMiddleware,allow_origins=[origin] if origin else [],
                   allow_methods=['GET','POST','OPTIONS'],allow_headers=['Content-Type','X-App-Authorization'],
                   allow_credentials=False,max_age=600)

@lru_cache(maxsize=1)
def db():return Store()
@lru_cache(maxsize=1)
def images():return Images()

@lru_cache(maxsize=1)
def admin_topups():return AdminTopups(db())


def user(x_app_authorization: str | None=Header(None,alias='X-App-Authorization')):
    if not x_app_authorization or not x_app_authorization.startswith('Bearer '):
        raise HTTPException(401,'Вход в приложение только через MAX')
    try:return auth.verify(x_app_authorization[7:])
    except auth.AuthError as exc: raise HTTPException(401,str(exc)) from exc


def admin(uid: str=Depends(user)):
    if uid not in config.admin_ids():raise HTTPException(403,'Только администратор')
    return uid

class SignIn(BaseModel):
    init_data: str = Field(min_length=20,max_length=20000)

class Generate(BaseModel):
    request_id: str=Field(min_length=8,max_length=120)
    provider: Literal['reapi','proxyapi']='reapi'  # Backward compatible; server always uses reAPI.
    model: Literal['grok','grok_detail','nano_banana_21','nano_banana_pro','gpt_image_26','gpt_image_26_flare','gpt_image_26_sunburst']='grok'
    prompt: str=Field(min_length=1,max_length=1800)
    style: Literal['realistic','advertising','illustration','cinematic','art']='realistic'
    aspect: Literal['1:1','4:5','3:2','2:3','16:9','9:16']='4:5'
    mode: Literal['text','reference']='text'
    reference_key: str=''
    @field_validator('prompt', mode='before')
    @classmethod
    def strip_prompt(cls, value):
        return value.strip() if isinstance(value, str) else value

class NewOrder(BaseModel):
    amount: int

class Approve(BaseModel):
    bank_reference: str=Field(min_length=8,max_length=140)
    amount: int
    receipt: str=Field(default='',max_length=300)
    receipt_number: str=Field(default='',max_length=100)
    receipt_url: str=Field(default='',max_length=1500)
    bank_without_id: bool=False
    bank_received_at: str=Field(default='',max_length=24)

class Resolve(BaseModel):
    success: bool
    output_key: str=''
    note: str=''

# User credit = 1000 internal units (10 RUB).
# Prices are server-side, ensuring the displayed price matches YDB reserve.
GENERATION_PRICE_KOPEKS = 400

def model_prices():
    return {
        'grok': 400,
        'grok_detail': 650,
        'gpt_image_26': 400,  # legacy alias of Flare
        'gpt_image_26_flare': 400,
        'gpt_image_26_sunburst': 650,
        'nano_banana_21': 400,
        'nano_banana_pro': 650,
    }

@app.get('/api/health')
def health():return {'status':'ok','project':'image-generator','database':'ydb'}

@app.post('/api/auth')
def signin(payload:SignIn):
    try:
        identity=auth.validate_generator_launch(payload.init_data)
        uid=identity['user_id']
        if config.flag('REQUIRE_CHANNEL_SUBSCRIPTION','1'):
            if not auth.is_subscriber(uid,os.environ['MAX_BOT_TOKEN'],os.getenv('MAX_CHANNEL_ID')):
                raise HTTPException(403,'Приложению необходима подписка на канал')
        try:
            db().register(
                uid,
                3000 if config.flag('WELCOME_BONUS_ENABLED', '1') else 0
            )
        except Exception as exc:
            import logging
            logging.getLogger(__name__).exception(
                "YDB registration failed"
            )
            raise HTTPException(
                status_code=503,
                detail="YDB_REGISTER_FAILED"
            ) from exc

        try:
            token = auth.mint(uid)
        except Exception as exc:
            import logging
            logging.getLogger(__name__).exception(
                "Session creation failed"
            )
            raise HTTPException(
                status_code=503,
                detail="SESSION_CREATE_FAILED"
            ) from exc

        return {
            'token': token,
            'user_id': uid,
            'admin': uid in config.admin_ids()
        }

    except auth.AuthError as exc:raise HTTPException(401,str(exc)) from exc

@app.get('/api/profile')
def profile(uid:str=Depends(user)):
    wallet=db().wallet(uid)
    return {'wallet':wallet,'price':GENERATION_PRICE_KOPEKS,'credits_per_ruble':0.1,
            'generation_enabled':config.flag('GENERATION_ENABLED'),
            'payments_enabled':config.flag('PAYMENTS_ENABLED'),
            'admin':uid in config.admin_ids(),
            'payment_qr_url':os.getenv('PAYMENT_QR_URL',''),
            'provider_selector_visible':config.flag('PROVIDER_SELECTOR_VISIBLE'),
            'provider_default':'reapi',
            'available_providers':['reapi'] if os.getenv('REAPI_API_KEY') else [],
            'available_models':['grok','grok_detail','gpt_image_26_flare','gpt_image_26_sunburst','nano_banana_21','nano_banana_pro'] if os.getenv('REAPI_API_KEY') else [],
            'model_prices':model_prices()}

def _reconcile_existing_image(uid,job,audit):
    """Read existing provider task and settle at most once; no paid generation POST."""
    if audit.get('provider')!='reapi':return False
    task_id=str(audit.get('task_id') or '')
    if not task_id:return False
    if job.get('status')=='reserved':
        # Avoid racing the original request while it may still be polling.
        try:
            created=datetime.fromisoformat(str(job['created_at']).replace('Z','+00:00'))
            if created.tzinfo is None:created=created.replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc)-created).total_seconds()<240:return False
        except (KeyError,TypeError,ValueError):return False
    elif job.get('status')!='unknown':return False
    result=provider.fetch_existing_reapi_result(task_id,str(audit.get('model') or ''))
    if result is None:return False
    raw=result.image
    _,ext=image_type(raw)
    output=images().key(uid,'results',job['job_id'],ext)
    images().put_image(output,raw)
    changed=db().settle(uid,job['job_id'],True,output)
    if changed:
        try:db().audit_provider(uid,job['job_id'],'reapi','completed',task_id,result.model,
                                result.reported_usage,result.elapsed_seconds)
        except Exception:logging.getLogger(__name__).exception('Recovered task audit update failed')
    return changed


@app.get('/api/history')
def history(uid:str=Depends(user)):
    result=db().history(uid)
    # Revisit old task IDs with GET only; a new paid generation is NEVER submitted.
    records=db().query('SELECT job_id, model, task_id, provider FROM igk_provider_audit WHERE user_id=$u',u=uid)
    audits={row['job_id']:row for row in records}
    # Limit work for responsiveness; errors leave the hold intact for admin review.
    for job in [j for j in result['jobs'] if j.get('status') in ('unknown','reserved')][:3]:
        try:
            if _reconcile_existing_image(uid,job,audits.get(job['job_id'],{})):
                # Reload to obtain the atomically committed output_key.
                result=db().history(uid)
        except Exception:
            logging.getLogger(__name__).exception('reAPI task recovery deferred for job %s',job.get('job_id'))
    models={row['job_id']:row.get('model','') for row in records}
    # A request_id is needed by the client to distinguish a confirmed failed/refunded
    # attempt from an uncertain result. It is already stored in igk_jobs.
    ids=db().query('SELECT job_id, request_id FROM igk_jobs WHERE user_id=$u ORDER BY created_at DESC LIMIT 30',u=uid)
    requests={row['job_id']:row['request_id'] for row in ids}
    for job in result['jobs']:
        job['request_id']=requests.get(job['job_id'],'')
        job['model']=models.get(job['job_id'],'')
        job['image_url']=images().url(job['output_key']) if job.get('output_key') and job.get('status')=='completed' else None
    return result

@app.post('/api/reference')
def reference(file:UploadFile=File(...),uid:str=Depends(user)):
    if not config.flag('GENERATION_ENABLED'):raise HTTPException(503,'Генерация пока закрыта')
    raw=file.file.read(8*1024*1024+1)
    try:
        ctype,ext=image_type(raw)
        if len(raw)>8*1024*1024:raise ValueError('Референс более 8 МБ')
        key=images().key(uid,'reference',uuid.uuid4().hex,ext)
        images().put_image(key,raw)
    except ValueError as exc:raise HTTPException(400,str(exc)) from exc
    return {'reference_key':key,'preview_url':images().url(key)}


def composed_prompt(p):
    styles={'realistic':'Фотореалистичное изображение, естественные фактуры.',
            'advertising':'Премиальная предметная рекламная фотография, коммерческая композиция.',
            'illustration':'Профессиональная художественная иллюстрация.',
            'cinematic':'Кинематографичный свет, выразительная композиция.',
            'art':'Авторская художественная стилистика.'}
    return p.prompt.strip()+'\n'+styles[p.style]+f'\nСоотношение сторон композиции: {p.aspect}.'

@app.post('/api/generate')
def generate(p:Generate,uid:str=Depends(user)):
    if not config.flag('GENERATION_ENABLED'):raise HTTPException(503,'Генерация пока выключена')
    # Provider is fixed on the server. The browser cannot force ProxyAPI.
    selected='reapi'
    if not os.getenv('REAPI_API_KEY'):
        raise HTTPException(503,'REAPI_API_KEY не настроен')
    price=model_prices()[p.model]
    reference_key=''
    if p.mode=='reference':
        prefix=images().key(uid,'reference','','')
        if not p.reference_key.startswith(prefix):raise HTTPException(400,'Референс не принадлежит пользователю')
        reference_key=p.reference_key
    prompt=composed_prompt(p)
    try:
        job,created=db().reserve(uid,p.request_id,p.mode,prompt,p.aspect,price,reference_key)
    except Conflict as exc:raise HTTPException(409,str(exc)) from exc
    if not created:
        return {'job_id':job['job_id'],'status':job['status'],'reused':True,
                'image_url':images().url(job['output_key']) if job.get('output_key') else None}
    jid=job['job_id']
    try:
        # Persist provider choice BEFORE contacting it, to support manual reconciliation.
        db().audit_provider(uid,jid,selected,'reserved',model=provider.reapi_model(p.model,p.mode,p.aspect))
    except Exception:
        db().settle(uid,jid,False,reason='Не удалось сохранить выбор провайдера до генерации')
        raise HTTPException(503,'Ошибка сохранения задания провайдера. Резерв возвращён.')
    provider_task_id=''
    def on_task_created(task_id,model):
        nonlocal provider_task_id
        provider_task_id=task_id
        # Best effort early persistence: useful even if the container times out later.
        db().audit_provider(uid,jid,selected,'reserved',task_id,model)
    try:
        source=images().get(reference_key) if reference_key else None
        url=images().url(reference_key) if reference_key and selected=='reapi' else ''
        result=provider.generate(prompt,p.mode,source,selected=selected,aspect=p.aspect,
                                 reference_url=url,model_choice=p.model,on_task_created=on_task_created)
        raw=result.image
        ctype,ext=image_type(raw)
        output=images().key(uid,'results',jid,ext)
        images().put_image(output,raw)
        db().settle(uid,jid,True,output)
        try:db().audit_provider(uid,jid,selected,'completed',result.task_id,result.model,result.reported_usage,result.elapsed_seconds)
        except Exception:pass  # settlement already committed; do not mark completed job as failed
        return {'job_id':jid,'status':'completed','reused':False,'image_url':images().url(output),'provider':selected}
    except provider.ProviderError as exc:
        recovered_id=exc.task_id or provider_task_id
        try:db().audit_provider(uid,jid,selected,'failed' if exc.definite else 'unknown',recovered_id,model=provider.reapi_model(p.model,p.mode,p.aspect),note=str(exc))
        except Exception:pass
        if exc.definite:
            db().settle(uid,jid,False,reason=str(exc))
        else:
            db().mark_unknown(uid,jid,(str(exc)+' '+exc.task_id).strip())
        raise HTTPException(502,str(exc)) from exc
    except Exception:
        try:db().audit_provider(uid,jid,selected,'unknown',provider_task_id,model=provider.reapi_model(p.model,p.mode,p.aspect),note='Ошибка выполнения или хранения результата')
        except Exception:pass
        db().mark_unknown(uid,jid,'Ошибка выполнения или хранения результата. Нужна проверка администратора.')
        raise HTTPException(502,'Результат требует проверки. Не отправляйте задание повторно.')

@app.get('/api/admin/provider-usage')
def admin_provider_usage(uid:str=Depends(admin)):
    """Audit records. Actual billed cost must be verified in providers' dashboards."""
    return {'items':db().provider_usage(), 'note':'reAPI usage may include USD credits; ProxyAPI billing is confirmed in its dashboard.'}

@app.post('/api/payments/orders')
def create_order(p:NewOrder,uid:str=Depends(user)):
    if not config.flag('PAYMENTS_ENABLED'):raise HTTPException(503,'Пополнения пока отключены')
    try:
        if topup_reminders.enabled():
            return db().create_order(uid,p.amount,queue_reminder=True)
        return db().create_order(uid,p.amount)
    except Conflict as exc:raise HTTPException(400,str(exc)) from exc

# Yandex timer uses POST / by default. The dedicated path is also supported.
@app.post('/', include_in_schema=False)
@app.post('/internal/topup-reminders', include_in_schema=False)
def send_topup_reminders(event=Body(default=None)):
    if not topup_reminders.enabled() or not topup_reminders.authorized(event):
        raise HTTPException(404, 'Not Found')
    return topup_reminders.run(db())


@app.get('/api/payments/orders')
def orders(uid:str=Depends(user)):
    return {'orders':admin_topups().enrich_user_orders(db().user_orders(uid))}

@app.post('/api/payments/orders/{order_id}/proof')
def proof(order_id:str,file:UploadFile=File(...),uid:str=Depends(user)):
    try:
        db().order(uid,order_id)
        raw=file.file.read(8*1024*1024+1)
        if raw.startswith(b'%PDF-'):ext='.pdf'
        else:_,ext=image_type(raw)
        key=images().key(uid,'proofs',order_id+'-'+uuid.uuid4().hex,ext)
        images().put_proof(key,raw)
        db().proof(uid,order_id,key)
        admin_topups().clear_clarification(order_id)
        return {'status':'review'}
    except (Conflict,ValueError) as exc:raise HTTPException(400,str(exc)) from exc

@app.get('/api/admin/orders')
def admin_orders(include_hidden:bool=False,uid:str=Depends(admin)):
    return {'orders':admin_topups().list(include_hidden)}

@app.get('/api/admin/orders/{order_id}')
def admin_order_detail(order_id:str,uid:str=Depends(admin)):
    try:
        result=admin_topups().detail(order_id)
        result['proof_url']=images().url(result['proof_key']) if result.get('proof_key') else ''
        return result
    except Conflict as exc:raise HTTPException(404,str(exc)) from exc

class ClarifyOrder(BaseModel):
    reason: str=Field(min_length=3,max_length=300)

@app.post('/api/admin/orders/{order_id}/approve')
def admin_approve(order_id:str,p:Approve,uid:str=Depends(admin)):
    if not config.flag('PAYMENTS_ENABLED'):raise HTTPException(503,'Пополнения отключены')
    try:
        changed=admin_topups().approve(order_id,p.bank_reference,p.amount,p.receipt,
            without_id=p.bank_without_id,received_at=p.bank_received_at,
            receipt_url=p.receipt_url,receipt_number=p.receipt_number)
        return {'status':'paid','credited':changed}
    except Conflict as exc:raise HTTPException(409,str(exc)) from exc

@app.post('/api/admin/orders/{order_id}/clarify')
def admin_clarify(order_id:str,p:ClarifyOrder,uid:str=Depends(admin)):
    try:
        admin_topups().clarify(order_id,p.reason)
        return {'status':'clarify'}
    except Conflict as exc:raise HTTPException(409,str(exc)) from exc

@app.post('/api/admin/orders/{order_id}/cancel')
def admin_cancel(order_id:str,uid:str=Depends(admin)):
    try:return {'changed':admin_topups().set_flag(order_id,'cancel')}
    except Conflict as exc:raise HTTPException(409,str(exc)) from exc

@app.post('/api/admin/orders/{order_id}/hide')
def admin_hide(order_id:str,uid:str=Depends(admin)):
    try:return {'changed':admin_topups().set_flag(order_id,'hide')}
    except Conflict as exc:raise HTTPException(409,str(exc)) from exc

@app.post('/api/admin/orders/{order_id}/restore')
def admin_restore(order_id:str,uid:str=Depends(admin)):
    try:return {'changed':admin_topups().set_flag(order_id,'restore')}
    except Conflict as exc:raise HTTPException(409,str(exc)) from exc

@app.post('/api/admin/orders/{order_id}/archive')
def admin_archive(order_id:str,uid:str=Depends(admin)):
    try:return {'changed':admin_topups().set_flag(order_id,'archive')}
    except Conflict as exc:raise HTTPException(409,str(exc)) from exc

@app.get('/api/admin/jobs')
def pending_jobs(uid:str=Depends(admin)):
    return {'jobs':db().admin_pending_jobs()}

@app.post('/api/admin/jobs/{user_id}/{job_id}/resolve')
def resolve_job(user_id:str,job_id:str,p:Resolve,uid:str=Depends(admin)):
    try:
        if p.success:
            expected=images().key(user_id,'results',job_id,'')
            if not p.output_key.startswith(expected) or not p.output_key.endswith(('.png','.jpg','.webp')):
                raise Conflict('Результат не соответствует заданию и пользователю')
            images().client.head_object(Bucket=images().bucket,Key=p.output_key)
        # Manual release only after bank/provider reconciliation.
        changed=db().settle(user_id,job_id,p.success,p.output_key,reason=p.note)
        return {'changed':changed}
    except Conflict as exc:raise HTTPException(409,str(exc)) from exc
