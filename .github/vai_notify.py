"""VAI build reporting. Managed by vai/apps/tools/build-notify."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import uuid

API = 'https://open.feishu.cn/open-apis/'
ENV = os.environ
APP = 'photocraft'


def request(url, token=None, data=None):
    headers = {'Content-Type': 'application/json', 'User-Agent': 'vai-build'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, body, headers)
    with urllib.request.urlopen(req, timeout=10) as resp:
        result = json.load(resp)
    if isinstance(result, dict) and result.get('code', 0):
        raise RuntimeError('Feishu code %d' % result['code'])
    return result


def send(text, identity, config):
    token = request(API + 'auth/v3/tenant_access_token/internal', data={
        'app_id': config['feishu_app_id'], 'app_secret': config['feishu_app_secret']
    })['tenant_access_token']
    chat = config.get('chat_id')
    if not chat:
        matches = []
        query = {'page_size': 100}
        while True:
            page = request(API + 'im/v1/chats?' + urllib.parse.urlencode(query), token)['data']
            matches.extend(c['chat_id'] for c in page['items'] if c['name'] == 'VAI')
            if not page.get('has_more'):
                break
            query['page_token'] = page['page_token']
        chat, = matches
    payload = dict(receive_id=chat, msg_type='text', content=json.dumps({'text': text}, ensure_ascii=False),
                   uuid=str(uuid.uuid5(uuid.NAMESPACE_URL, identity)))
    for attempt in range(3):
        try:
            result = request(API + 'im/v1/messages?receive_id_type=chat_id', token, payload)
            if not result['data']['message_id']:
                raise RuntimeError('Missing receipt')
            print('Feishu accepted the build notification', file=sys.stderr)
            return
        except (OSError, RuntimeError):
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def label(value):
    return re.sub(r'[^\w .:/()+,=@-]', '_', str(value))[:100]


# Only emit known classifications and numeric codes. Never relay raw build output.
def diagnostic(line):
    for pattern, text in (
        ('runner.*(lost|disconnect|offline|not available|unavailable)|lost communication.*runner', '执行器离线或失联'),
        ('runner.*(pick up|waiting|queued|assigned|requested|matching|label)', '执行器调度异常'),
        ('runner.*(failed|error|cannot|could not|not found)', '执行器异常'),
        ('no space left', '磁盘空间不足'), ('out of memory|oomkilled', '内存不足'),
        ('permission denied|forbidden|unauthorized', '权限或认证失败'),
        ('timed? ?out|deadline exceeded', '操作超时'), ('connection refused', '连接被拒绝'),
        ('manifest unknown|no matching manifest', '找不到匹配的镜像清单'),
        ('not found|no such file', '缺少文件或依赖'), ('failed to push', '镜像推送失败'),
        ('failed to solve', 'Docker 构建失败'), ('test failed|tests failed', '测试失败'),
        ('error: could not compile|compilation failed', '编译失败'),
    ):
        if re.search(pattern, line, re.I):
            return text
    code = re.search(r'\b(exit code|status code|HTTP|error code|code)[: =]+(\d{1,6})\b', line, re.I)
    return ' '.join(code.groups()) if code else ''


def failures(repo, run, attempt):
    def github(path):
        return request('https://api.github.com/repos/' + repo + path, ENV['GH_TOKEN'])
    details, cancelled = [], []
    for page in range(1, 11):
        jobs = github(f'/actions/runs/{run}/attempts/{attempt}/jobs?per_page=100&page={page}')['jobs']
        for job in jobs:
            if job['conclusion'] not in ('failure', 'timed_out', 'action_required', 'startup_failure', 'cancelled'):
                continue
            steps = [label(s['name']) for s in job.get('steps', []) if s['conclusion'] in ('failure', 'cancelled')]
            bucket = cancelled if job['conclusion'] == 'cancelled' else details
            if len(bucket) >= 8:
                continue
            notes = []
            try:
                annotations = github('/check-runs/%d/annotations?per_page=100' % job['id'])
                for item in annotations:
                    if item['annotation_level'] == 'failure':
                        reason = diagnostic(item['message'])
                        if reason and reason not in notes:
                            notes.append(reason)
            except Exception:
                pass
            bucket.append(' → '.join([label(job['name'])] + steps[:3] + [job['conclusion']] + notes[:3]))
            if len(details) == 8:
                return details
        if len(jobs) < 100:
            break
    return (details + cancelled)[:8]


# UTC activation boundary. A re-run retains the original run creation time.
ENABLED_AFTER = '2026-12-23T14:29:04Z'


def eligible(run, repo):
    if not run or repo != 'ictrektech/' + APP:
        return False
    path = run.get('path', '').split('@')[0]
    return (path in {
        '.github/workflows/vos-release.yml', '.github/workflows/release.yml',
        '.github/workflows/ictrek-release.yaml', '.github/workflows/vivipi.yml',
        '.github/workflows/prepare-paired-release.yml', '.github/workflows/vivichamber-desktop.yml',
        '.github/workflows/vos-desktop.yml',
    } and run.get('created_at', '') > ENABLED_AFTER
        and run.get('run_attempt') == 1
        and run.get('event') in ('push', 'workflow_dispatch')
        and run.get('conclusion') in ('success', 'failure', 'timed_out', 'startup_failure')
        and (run.get('head_repository') or {}).get('full_name') == repo)


def actions():
    repo = ENV['GITHUB_REPOSITORY']
    event = json.loads(Path(ENV['GITHUB_EVENT_PATH']).read_text())
    run = event.get('workflow_run')
    if run:
        if not eligible(run, repo):
            return
        number, attempt = int(run['id']), int(run['run_attempt'])
        status, ref, title = run['conclusion'], run['head_branch'], run['name']
    else:
        if APP != 'ComfyUI' or repo != 'ictrektech/ComfyUI' or ENV.get('GITHUB_RUN_ATTEMPT') != '1':
            return
        number, attempt = int(ENV['GITHUB_RUN_ID']), int(ENV['GITHUB_RUN_ATTEMPT'])
        status, ref, title = ENV['BUILD_RESULT'], ENV['GITHUB_REF_NAME'], ENV['GITHUB_WORKFLOW']
    result = {'success': '成功', 'cancelled': '已取消', 'failure': '失败', 'timed_out': '超时',
              'skipped': '已跳过', 'test': '通知测试（未构建）'}.get(status, label(status))
    link = f'https://github.com/{repo}/actions/runs/{number}/attempts/{attempt}'
    lines = [f'【构建{result}】{APP} · {label(ref)}', f'{label(title)} · 第 {attempt} 次执行']
    if status not in ('success', 'test', 'skipped'):
        try:
            lines.extend(failures(repo, number, attempt) or ['无失败步骤记录，请查看运行日志'])
        except Exception:
            lines.append('无法读取失败步骤，请查看运行日志')
    send('\n'.join(lines + [link]), link, dict(feishu_app_id=ENV['FEISHU_APP_ID'],
         feishu_app_secret=ENV['FEISHU_APP_SECRET'], chat_id=ENV['VAI_FEISHU_CHAT_ID']))


def image_build(args):
    start = time.monotonic()
    notes = []
    child = subprocess.Popen(args, env=dict(ENV, VAI_BUILD_ACTIVE='1'), stderr=subprocess.PIPE)
    for raw in child.stderr:
        sys.stderr.buffer.write(raw)
        sys.stderr.buffer.flush()
        reason = diagnostic(raw[:2000].decode(errors='replace'))
        if reason and reason not in notes:
            notes.append(reason)
    status = child.wait()
    status = status if status >= 0 else 128 - status
    try:
        config = json.loads((Path.home() / '.feishu.json').read_text())
        config['chat_id'] = ENV.get('VAI_FEISHU_CHAT_ID')
        fields = [label(k + '=' + v) for k, v in zip(args[2:], args[3:])
                  if k in ('--sheet', '--target', '--profile', '--images', '--version') and not v.startswith('-')]
        outcome = '失败' if status else '成功'
        text = [f'【镜像构建{outcome}】{APP}', ' '.join([Path(args[1]).name] + fields),
                f'耗时 {int(time.monotonic() - start)} 秒']
        if status:
            text.append(f'退出码 {status} ' + '，'.join(notes[-4:]))
        send('\n'.join(text), str(uuid.uuid4()), config)
    except Exception as exc:
        print('Feishu notification failed:', type(exc).__name__, file=sys.stderr)
    return status


if __name__ == '__main__':
    if len(sys.argv) > 1:
        sys.exit(image_build(sys.argv[1:]))
    actions()
