"""Local one-shot HTTP sync; scheduled independently of the development web service."""
import argparse
import hashlib
import ipaddress
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import tempfile
import time
import urllib.request
from contextlib import contextmanager

from config import settings
from features.lark_sync.design_snapshot import FORMAT_VERSION, LEGACY_FORMAT_VERSION, export_payload, json_bytes, write_package


@contextmanager
def exclusive_run(path: Path):
    with path.open('a+b') as handle:
        handle.seek(0)
        handle.write(b'0')
        handle.flush()
        handle.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            handle.seek(0)
            if os.name == 'nt':
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError('同步服务器不应重定向，请检查 IP 与代理配置')


def sync(server_ip: str, database: Path, state_dir: Path):
    server = str(ipaddress.IPv4Address(server_ip))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    url = f'http://{server}:3003/api/design-sync'
    payload = export_payload(database)
    digest = hashlib.sha256(payload).hexdigest()
    request = urllib.request.Request(url + '/check', data=json_bytes({'sha256': digest}), headers={'Content-Type': 'application/json'})
    with opener.open(request, timeout=15) as response:
        status = json.load(response)
    server_format = status.get('format', LEGACY_FORMAT_VERSION)
    if server_format not in (LEGACY_FORMAT_VERSION, FORMAT_VERSION):
        raise ValueError(f'服务器数据格式 {server_format} 不受支持')
    if server_format != FORMAT_VERSION:
        payload = export_payload(database, server_format)
        digest = hashlib.sha256(payload).hexdigest()
        request = urllib.request.Request(url + '/check', data=json_bytes({'sha256': digest}), headers={'Content-Type': 'application/json'})
        with opener.open(request, timeout=15) as response:
            status = json.load(response)
    if not status['needs_upload']:
        return {'changed': False, 'bytes': 0}
    with tempfile.TemporaryDirectory(dir=state_dir, prefix='export-') as temporary:
        package = Path(temporary) / 'query.zip'
        write_package(payload, package, server_format)
        with package.open('rb') as stream:
            request = urllib.request.Request(url + '/upload', data=stream, headers={
                'Content-Type': 'application/zip', 'Content-Length': str(package.stat().st_size),
            })
            with opener.open(request, timeout=180) as response:
                result = json.load(response)
        if result.get('sha256') != digest or not result.get('ready'):
            raise ValueError('服务器未确认当前数据已生效')
        return {'changed': True, 'bytes': package.stat().st_size, 'version': result['version']}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--server-ip', required=True)
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--tasks-dir', type=Path, required=True)
    parser.add_argument('--state-dir', type=Path, required=True)
    args = parser.parse_args()
    args.state_dir.mkdir(parents=True, exist_ok=True)
    settings.TASKS_DIR = args.tasks_dir
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s', handlers=[
        logging.StreamHandler(), RotatingFileHandler(args.state_dir / 'sync.log', maxBytes=2*1024*1024, backupCount=3, encoding='utf-8'),
    ])
    with exclusive_run(args.state_dir / 'sync.lock') as acquired:
        if not acquired:
            logging.info('上次同步仍在运行，跳过本次')
            return 0
        started = time.monotonic()
        try:
            result = sync(args.server_ip, args.database, args.state_dir)
            logging.info('同步成功 %s elapsed=%.2fs', result, time.monotonic() - started)
            return 0
        except Exception as error:
            logging.error('同步失败，下次自动重试：%s', error)
            return 1


if __name__ == '__main__':
    raise SystemExit(main())
