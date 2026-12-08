"""Server-only entrypoint. The reverse proxy is the sole ingress and enforces upload IP ACLs."""
import argparse
import os
import tempfile
import zipfile
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from database import get_db
from design_app import app as local_app
from features.lark_sync.design_snapshot import MAX_UPLOAD, SnapshotStore

store = SnapshotStore(Path(os.environ.get('DESIGN_SNAPSHOT_DIR', 'data/design-snapshots')))
app = FastAPI(title='服务器字段查询', docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(local_app.router)


def snapshot_db():
    with store.session() as db:
        yield db


app.dependency_overrides[get_db] = snapshot_db


@app.get('/api/detail-catalog/sync-status')
def sync_status():
    return store.status()


class CheckRequest(BaseModel):
    sha256: str = Field(pattern=r'^[a-f0-9]{64}$')


@app.post('/api/design-sync/check')
def check(request: CheckRequest):
    return store.check(request.sha256)


@app.post('/api/design-sync/upload')
async def upload(request: Request):
    if request.headers.get('content-type') != 'application/zip':
        raise HTTPException(415, '请上传 application/zip 数据包')
    with tempfile.TemporaryDirectory(dir=store.root, prefix='upload-') as directory:
        path = Path(directory) / 'package.zip'
        size = 0
        with path.open('wb') as stream:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_UPLOAD:
                    raise HTTPException(413, '上传包超过 200 MiB 限制')
                stream.write(chunk)
        try:
            return await run_in_threadpool(store.publish, path)
        except (ValueError, TypeError, KeyError, zipfile.BadZipFile, SQLAlchemyError, OverflowError) as error:
            # SQLAlchemy exceptions can contain data; never return database statements/rows.
            message = str(error) if isinstance(error, ValueError) else '查询数据格式错误或校验失败'
            raise HTTPException(422, message) from error


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='离线数据回退；先停止后端并暂停本机同步')
    parser.add_argument('command', choices=['rollback'])
    parser.add_argument('version')
    args = parser.parse_args()
    store.rollback(args.version)
    print(store.status())
