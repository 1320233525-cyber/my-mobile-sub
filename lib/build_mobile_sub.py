#!/usr/bin/env python3
"""iPhone 独立云端订阅构建脚本（支持 Karing + Shadowrocket）。

复用仓库根目录的 routing.yaml，不修改任何 Mac 本地运行脚本与配置：
  1. 拉取 routing.yaml 中定义的免费订阅源（或读取 --input-yaml 本地样本）
  2. 过滤不支持协议、广告关键词、畸形节点，并按协议+地址+端口去重
  3. 启动临时 mihomo 实例分块测活（Comfy + PikPak），含坏节点自动二分剔除容错
  4. 按同 /24 网段限额进行高多样性筛选（默认最多保留 80 个，兼顾海外初筛与国内存活率）
  5. 输出：
     - karing-clash.yaml   : Karing/Clash 完整配置（AUTO / FALLBACK / PIKPAK 全部 lazy 省流量，并通过 mihomo -t 校验）
     - shadowrocket.txt    : Shadowrocket Base64 节点订阅（标准 URI）
     - shadowrocket.conf   : Shadowrocket 分流规则（同步自 routing.yaml）
     - meta.json           : 构建元信息（更新时间、数量、体积、协议分布）
     - index.html          : 轻量状态页（配合 GitHub Pages 手机端一键复制订阅链接）
"""
import argparse
import base64
import copy
import datetime
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter

import yaml

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_ROUTING = os.path.join(REPO_ROOT, 'routing.yaml')
DEFAULT_OUT = os.path.join(REPO_ROOT, 'dist')

# 不读取系统代理环境变量的 opener（避免本地测试被代理干扰）
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_UA = 'clash-verge/v1.7.7 mihomo/1.19'

# mihomo 已知常见合法 Shadowsocks 加密方式（提前剔除废弃/畸形加密防止启动失败）
_SS_VALID_CIPHERS = {
    'aes-128-gcm', 'aes-192-gcm', 'aes-256-gcm',
    'aes-128-cfb', 'aes-192-cfb', 'aes-256-cfb',
    'aes-128-ctr', 'aes-192-ctr', 'aes-256-ctr',
    'rc4-md5', 'chacha20-ietf', 'xchacha20',
    'chacha20-ietf-poly1305', 'xchacha20-ietf-poly1305',
    '2022-blake3-aes-128-gcm', '2022-blake3-aes-256-gcm',
    '2022-blake3-chacha20-poly1305', 'none',
}

_INVALID_SERVERS = {'', '127.0.0.1', '0.0.0.0', '::1', '::', 'localhost'}


class BuildError(Exception):
    pass


# ---------- 1. 读取配置与拉取订阅 ----------

def load_routing(path):
    with open(path, encoding='utf-8') as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise BuildError('routing.yaml 格式无效')
    return data


def _http_get_bytes(url, timeout=25):
    req = urllib.request.Request(url, headers={'User-Agent': _UA})
    with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
        return resp.read()


def fetch_sources(routing, use_mirror=False):
    """拉取全部免费订阅源，返回 [(label, bytes_content), ...]。"""
    upd = routing.get('update', {})
    sources = upd.get('sources', [])
    mirror = (upd.get('mirror', '') or '').strip()
    if not sources:
        raise BuildError('routing.yaml 未配置任何 update.sources')

    results = []
    for idx, url in enumerate(sources, 1):
        attempts = []
        if use_mirror and mirror:
            attempts.append(('镜像', mirror + url))
            attempts.append(('直连', url))
        else:
            attempts.append(('直连', url))
            if mirror:
                attempts.append(('镜像', mirror + url))

        content = None
        for mode_label, target_url in attempts:
            for retry in range(2):
                try:
                    data = _http_get_bytes(target_url, timeout=25)
                    if data and len(data) > 64:
                        content = data
                        print(f'  源{idx} [{mode_label}] 成功: {len(data)} bytes')
                        break
                except Exception as e:
                    if retry == 1:
                        print(f'  源{idx} [{mode_label}] 失败: {e}')
                    time.sleep(1.0)
            if content is not None:
                break
        if content is not None:
            results.append((f'source-{idx}', content))
        else:
            print(f'  ⚠️ 源{idx} 拉取失败，已跳过')
    return results


# ---------- 2. 解析、校验与去重 ----------

def _clean_name(name):
    s = str(name or '').strip()
    s = re.sub(r'[\r\n\t]+', ' ', s)
    s = re.sub(r'\s{2,}', ' ', s)
    return s


def _parse_port(val):
    try:
        p = int(val)
        return p if 1 <= p <= 65535 else None
    except (TypeError, ValueError):
        return None


def _is_valid_proxy_basic(p, supported_types, bad_keywords):
    if not isinstance(p, dict):
        return False
    typ = str(p.get('type') or '').strip().lower()
    if typ not in supported_types:
        return False
    name = _clean_name(p.get('name'))
    if not name:
        return False
    name_low = name.lower()
    for kw in bad_keywords:
        if kw and kw.lower() in name_low:
            return False

    server = str(p.get('server') or '').strip()
    if not server or server.lower() in _INVALID_SERVERS:
        return False
    if any(ch.isspace() for ch in server):
        return False
    port = _parse_port(p.get('port'))
    if port is None:
        return False

    # 协议关键字段校验
    if typ == 'ss':
        cipher = str(p.get('cipher') or '').strip().lower()
        if cipher not in _SS_VALID_CIPHERS or not p.get('password'):
            return False
    elif typ == 'ssr':
        if not p.get('cipher') or not p.get('password') or not p.get('protocol') or not p.get('obfs'):
            return False
    elif typ == 'vmess':
        if not p.get('uuid'):
            return False
        if 'alterId' in p:
            try:
                int(p['alterId'])
            except (TypeError, ValueError):
                return False
    elif typ == 'vless':
        if not p.get('uuid'):
            return False
    elif typ == 'trojan':
        if not p.get('password'):
            return False
    elif typ == 'hysteria2':
        if not p.get('password'):
            return False
    elif typ == 'hysteria':
        if not (p.get('auth-str') or p.get('auth_str') or p.get('auth')):
            return False
    return True


def _proxy_dedup_key(p):
    """按 协议 + 服务器 + 端口 + 核心凭据 去重，避免同一节点不同马甲名重复收录。"""
    typ = str(p.get('type', '')).lower()
    server = str(p.get('server', '')).strip().lower()
    port = int(p.get('port', 0))
    cred = str(
        p.get('uuid')
        or p.get('password')
        or p.get('auth-str')
        or p.get('auth_str')
        or p.get('username')
        or ''
    )
    net = str(p.get('network') or '')
    path = ''
    if isinstance(p.get('ws-opts'), dict):
        path = str(p['ws-opts'].get('path') or '')
    elif isinstance(p.get('grpc-opts'), dict):
        path = str(p['grpc-opts'].get('grpc-service-name') or '')
    return (typ, server, port, cred, net, path)


def parse_and_dedup(raw_blobs, routing):
    """解析订阅 YAML 内容，过滤非法/广告节点并联合去重。"""
    upd = routing.get('update', {})
    supported = {str(t).strip().lower() for t in upd.get('supported_types', [])}
    bad = [str(k) for k in upd.get('bad_keywords', [])]

    cleaned = []
    seen_keys = set()
    seen_names = set()
    stats = {'sources': len(raw_blobs), 'raw_total': 0, 'kept': 0, 'dup_skipped': 0, 'invalid_skipped': 0}

    for label, blob in raw_blobs:
        try:
            text = blob.decode('utf-8', errors='ignore') if isinstance(blob, bytes) else str(blob)
            doc = yaml.safe_load(text)
        except Exception as e:
            print(f'  跳过 {label}（YAML 解析失败: {str(e)[:80]}）')
            continue

        items = doc.get('proxies') if isinstance(doc, dict) else (doc if isinstance(doc, list) else None)
        if not isinstance(items, list) or not items:
            print(f'  跳过 {label}（无 proxies 节点列表）')
            continue

        added = 0
        for item in items:
            stats['raw_total'] += 1
            if not _is_valid_proxy_basic(item, supported, bad):
                stats['invalid_skipped'] += 1
                continue

            node = copy.deepcopy(item)
            node['type'] = str(node['type']).strip().lower()
            node['server'] = str(node['server']).strip()
            node['port'] = int(node['port'])
            if node['type'] == 'vmess' and 'alterId' in node:
                node['alterId'] = int(node['alterId'])

            dkey = _proxy_dedup_key(node)
            if dkey in seen_keys:
                stats['dup_skipped'] += 1
                continue
            seen_keys.add(dkey)

            base_name = _clean_name(node['name'])
            name = base_name
            suffix = 2
            while name in seen_names:
                name = f'{base_name} #{suffix}'
                suffix += 1
            seen_names.add(name)
            node['name'] = name

            cleaned.append(node)
            added += 1

        print(f'  {label}: 新增 {added} 个有效去重节点')

    stats['kept'] = len(cleaned)
    print(
        f'  汇总：原始 {stats["raw_total"]} → 保留 {stats["kept"]} '
        f'(去重 {stats["dup_skipped"]} / 过滤无效 {stats["invalid_skipped"]})'
    )
    return cleaned, stats


# ---------- 3. mihomo 校验与畸形节点二分剔除 ----------

def find_mihomo(explicit=None):
    if explicit:
        if os.path.isfile(explicit) and os.access(explicit, os.X_OK):
            return os.path.abspath(explicit)
        raise BuildError(f'指定的 mihomo 不可执行: {explicit}')
    local = os.path.join(REPO_ROOT, 'mihomo')
    if os.path.isfile(local) and os.access(local, os.X_OK):
        return local
    found = shutil.which('mihomo')
    if found:
        return found
    return None


def find_mmdb(explicit=None):
    if explicit:
        if os.path.isfile(explicit):
            return os.path.abspath(explicit)
        raise BuildError(f'指定的 country.mmdb 不存在: {explicit}')
    local = os.path.join(REPO_ROOT, 'country.mmdb')
    if os.path.isfile(local):
        return local
    return None


def prepare_workdir(tmp_dir, mmdb_path):
    if mmdb_path and os.path.isfile(mmdb_path):
        dst = os.path.join(tmp_dir, 'country.mmdb')
        if not os.path.exists(dst):
            try:
                os.symlink(mmdb_path, dst)
            except OSError:
                shutil.copy2(mmdb_path, dst)


def validate_yaml_with_mihomo(mihomo_bin, workdir, yaml_path):
    p = subprocess.run(
        [mihomo_bin, '-d', workdir, '-t', '-f', yaml_path],
        capture_output=True, text=True, timeout=30
    )
    return p.returncode == 0, (p.stdout + p.stderr).strip()


def _test_proxy_batch(mihomo_bin, workdir, proxies):
    cfg = {
        'mode': 'rule',
        'log-level': 'silent',
        'ipv6': False,
        'proxies': proxies,
        'rules': ['MATCH,DIRECT'],
    }
    pfile = os.path.join(workdir, '_batch_check.yaml')
    with open(pfile, 'w', encoding='utf-8') as f:
        yaml.safe_dump(cfg, f, allow_unicode=True, sort_keys=False)
    ok, _ = validate_yaml_with_mihomo(mihomo_bin, workdir, pfile)
    return ok


def sanitize_proxies_with_mihomo(mihomo_bin, workdir, proxies):
    """通过 mihomo -t 验证节点集合；如免费源混入畸形节点，自动二分剔除坏节点。"""
    if not proxies:
        return []
    if _test_proxy_batch(mihomo_bin, workdir, proxies):
        return proxies

    print('  ⚠️ 检测到免费源中存在不被 mihomo 接受的畸形节点，开始二分自动剔除…')

    def filter_rec(batch):
        if not batch:
            return []
        if _test_proxy_batch(mihomo_bin, workdir, batch):
            return batch
        if len(batch) == 1:
            print(f'    剔除畸形节点: {batch[0].get("name", "?")}')
            return []
        mid = len(batch) // 2
        return filter_rec(batch[:mid]) + filter_rec(batch[mid:])

    good = filter_rec(proxies)
    print(f'  畸形节点清理完成：保留 {len(good)} / {len(proxies)}')
    return good


# ---------- 4. 临时 mihomo 分块测活 ----------

def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def probe_nodes(mihomo_bin, workdir, proxies, routing, chunk_size=100):
    """在独立临时 mihomo 实例中对 Comfy 和 PikPak 分别测活。"""
    probe_cfg_r = routing.get('probe', {})
    comfy_url = probe_cfg_r.get('comfy_url', 'https://cloud.comfy.org/assets/favicon.ico')
    comfy_timeout = int(probe_cfg_r.get('comfy_timeout_ms', 4000))
    pikpak_url = probe_cfg_r.get('pikpak_url', 'https://inapp.mypikpak.com/ping')
    pikpak_timeout = int(probe_cfg_r.get('pikpak_timeout_ms', 5000))

    mp = _free_port()
    ctrl = _free_port()
    while ctrl == mp:
        ctrl = _free_port()

    chunks = [proxies[i:i + chunk_size] for i in range(0, len(proxies), chunk_size)]
    groups = []
    for idx, chunk in enumerate(chunks):
        groups.append({
            'name': f'PROBE_{idx}',
            'type': 'url-test',
            'url': comfy_url,
            'interval': 600,
            'lazy': True,
            'proxies': [p['name'] for p in chunk],
        })

    probe_cfg = {
        'mixed-port': mp,
        'allow-lan': False,
        'mode': 'rule',
        'log-level': 'warning',
        'ipv6': False,
        'external-controller': f'127.0.0.1:{ctrl}',
        'proxies': proxies,
        'proxy-groups': groups,
        'rules': ['MATCH,DIRECT'],
    }
    probe_yaml = os.path.join(workdir, 'probe.yaml')
    with open(probe_yaml, 'w', encoding='utf-8') as f:
        yaml.safe_dump(probe_cfg, f, allow_unicode=True, sort_keys=False)

    log_path = os.path.join(workdir, 'probe.log')
    with open(log_path, 'w', encoding='utf-8') as log_fp:
        proc = subprocess.Popen(
            [mihomo_bin, '-d', workdir, '-f', probe_yaml],
            stdout=log_fp, stderr=subprocess.STDOUT
        )
        try:
            ready = False
            for _ in range(40):
                try:
                    req = urllib.request.Request(f'http://127.0.0.1:{ctrl}/version')
                    with _DIRECT_OPENER.open(req, timeout=1) as r:
                        r.read()
                    ready = True
                    break
                except Exception:
                    if proc.poll() is not None:
                        break
                    time.sleep(0.25)

            if not ready:
                log_fp.flush()
                tail = ''
                try:
                    with open(log_path, encoding='utf-8', errors='ignore') as rf:
                        tail = rf.read()[-600:]
                except OSError:
                    pass
                raise BuildError(f'临时 mihomo 实例启动失败：\n{tail.strip()}')

            def group_delay(gname, url, timeout_ms):
                q = urllib.parse.urlencode({'url': url, 'timeout': timeout_ms})
                last_err = ''
                for _ in range(2):
                    try:
                        req = urllib.request.Request(
                            f'http://127.0.0.1:{ctrl}/group/{gname}/delay?{q}'
                        )
                        with _DIRECT_OPENER.open(req, timeout=90) as r:
                            data = json.load(r)
                            return data if isinstance(data, dict) else {}
                    except urllib.error.HTTPError as e:
                        last_err = f'HTTP {e.code}'
                    except Exception as e:
                        last_err = str(e)
                    time.sleep(0.5)
                print(f'  ⚠️ 分组 {gname} 测活失败 ({last_err})')
                return {}

            comfy, pikpak = {}, {}
            print(f'  测活共 {len(chunks)} 组（每组最多 {chunk_size} 个节点）…')
            for idx in range(len(chunks)):
                gname = f'PROBE_{idx}'
                c_res = group_delay(gname, comfy_url, comfy_timeout)
                p_res = group_delay(gname, pikpak_url, pikpak_timeout)
                comfy.update({k: int(v) for k, v in c_res.items() if isinstance(v, (int, float)) and v > 0})
                pikpak.update({k: int(v) for k, v in p_res.items() if isinstance(v, (int, float)) and v > 0})
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=2)
                    except Exception:
                        pass

    print(f'  测活结果：Comfy 可用 {len(comfy)} / PikPak 可用 {len(pikpak)}')
    return comfy, pikpak


# ---------- 5. 多样性精选（同 /24 网段限额） ----------

def _subnet_bucket(server):
    """提取网段/主机桶标识，用于限制同一批同段 IP 占满名额。"""
    s = str(server or '').strip().lower()
    try:
        ip = ipaddress.ip_address(s)
        if ip.version == 4:
            parts = s.split('.')
            return 'v4:' + '.'.join(parts[:3])
        exploded = ip.exploded.split(':')
        return 'v6:' + ':'.join(exploded[:4])
    except ValueError:
        parts = s.split('.')
        if len(parts) >= 2:
            return 'dom:' + '.'.join(parts[-2:])
        return 'dom:' + s


def select_diverse_nodes(proxies, comfy, pikpak, limit=80, max_per_subnet=4):
    """优先选双通节点，再补单通节点；第一轮限同网段数量，不足 limit 时第二轮回补。"""
    by_name = {p['name']: p for p in proxies}

    if comfy or pikpak:
        both = [n for n in by_name if n in comfy and n in pikpak]
        both.sort(key=lambda n: max(comfy[n], pikpak[n]))

        comfy_only = [n for n in by_name if n in comfy and n not in pikpak]
        comfy_only.sort(key=lambda n: comfy[n])

        pikpak_only = [n for n in by_name if n in pikpak and n not in comfy]
        pikpak_only.sort(key=lambda n: pikpak[n])

        ordered_names = both + comfy_only + pikpak_only
    else:
        ordered_names = [p['name'] for p in proxies]

    selected_names = []
    deferred_names = []
    bucket_counts = Counter()

    for n in ordered_names:
        if len(selected_names) >= limit:
            break
        bucket = _subnet_bucket(by_name[n].get('server'))
        if max_per_subnet > 0 and bucket_counts[bucket] >= max_per_subnet:
            deferred_names.append(n)
            continue
        bucket_counts[bucket] += 1
        selected_names.append(n)

    # 若受同网段限额影响未满 limit，按优先级顺位回补
    for n in deferred_names:
        if len(selected_names) >= limit:
            break
        selected_names.append(n)

    return [by_name[n] for n in selected_names]


# ---------- 6. 生成 Karing / Clash 完整配置 ----------

def build_karing_clash_config(proxies, routing):
    """生成移动端友好的 Clash/Mihomo 配置（全 lazy 测速省流量，不含桌面端冲突项）。"""
    names = [p['name'] for p in proxies]
    groups_cfg = routing.get('groups', {})

    auto_cfg = dict(groups_cfg.get('auto', {}))
    auto_url = auto_cfg.get('url', 'https://cloud.comfy.org/assets/favicon.ico')
    auto_interval = int(auto_cfg.get('interval', 600))
    auto_tolerance = int(auto_cfg.get('tolerance', 300))

    pikpak_cfg = dict(groups_cfg.get('pikpak', {}))
    pikpak_url = pikpak_cfg.get('url', 'https://inapp.mypikpak.com/ping')
    pikpak_interval = int(pikpak_cfg.get('interval', 600))
    pikpak_tolerance = int(pikpak_cfg.get('tolerance', 300))

    # 移动端所有自动测速组统一 lazy: true，空闲时不偷偷消耗手机流量与电量
    proxy_groups = [
        {
            'name': 'PROXY',
            'type': 'select',
            'proxies': ['AUTO', 'FALLBACK', 'DIRECT'] + names,
        },
        {
            'name': 'AUTO',
            'type': 'url-test',
            'url': auto_url,
            'interval': auto_interval,
            'tolerance': auto_tolerance,
            'lazy': True,
            'proxies': list(names),
        },
        {
            'name': 'FALLBACK',
            'type': 'fallback',
            'url': auto_url,
            'interval': auto_interval,
            'lazy': True,
            'proxies': list(names),
        },
        {
            'name': 'PIKPAK',
            'type': 'url-test',
            'url': pikpak_url,
            'interval': pikpak_interval,
            'tolerance': pikpak_tolerance,
            'lazy': True,
            'proxies': list(names),
        },
    ]

    rules = [
        'IP-CIDR,127.0.0.0/8,DIRECT,no-resolve',
        'IP-CIDR,10.0.0.0/8,DIRECT,no-resolve',
        'IP-CIDR,172.16.0.0/12,DIRECT,no-resolve',
        'IP-CIDR,192.168.0.0/16,DIRECT,no-resolve',
    ]
    for d in routing.get('pikpak_domains', []):
        rules.append(f'DOMAIN-SUFFIX,{d},PIKPAK')
    for kw in routing.get('pikpak_keywords', []):
        rules.append(f'DOMAIN-KEYWORD,{kw},PIKPAK')
    for d in routing.get('proxy_domains', []):
        rules.append(f'DOMAIN-SUFFIX,{d},PROXY')
    rules.append('DOMAIN-SUFFIX,cn,DIRECT')
    rules.append('GEOIP,CN,DIRECT')
    rules.append(f'MATCH,{routing.get("default_route", "PROXY")}')

    # 不强制写入桌面 mixed-port/external-controller/tun/fake-ip，
    # 交由 Karing iOS 原生 VPN 生命周期管理，确保关闭即彻底释放网络、无 DNS 残留
    return {
        'mode': 'rule',
        'allow-lan': False,
        'ipv6': False,
        'log-level': 'warning',
        'proxies': copy.deepcopy(proxies),
        'proxy-groups': proxy_groups,
        'rules': rules,
    }


# ---------- 7. 生成 Shadowrocket URI 订阅与分流规则 ----------

def _format_host(server):
    s = str(server).strip()
    if ':' in s and not s.startswith('['):
        return f'[{s}]'
    return s


def _b64(text):
    return base64.b64encode(text.encode('utf-8')).decode('ascii')


def _b64_urlsafe_nopad(text):
    return base64.urlsafe_b64encode(text.encode('utf-8')).decode('ascii').rstrip('=')


def _qs(params):
    clean = [(k, str(v)) for k, v in params if v is not None and str(v) != '']
    return urllib.parse.urlencode(clean, quote_via=urllib.parse.quote)


def _truthy(val):
    return str(val).lower() in ('1', 'true', 'yes')


def proxy_to_uri(p):
    """将单个 Clash/mihomo 节点字典转换为 Shadowrocket 兼容的标准 URI；无法转换返回 None。"""
    typ = str(p.get('type') or '').lower()
    name = urllib.parse.quote(str(p.get('name') or 'node'), safe='')
    host = _format_host(p['server'])
    port = int(p['port'])

    if typ == 'ss':
        cipher = str(p.get('cipher') or '').strip()
        password = str(p.get('password') or '')
        if not cipher or not password:
            return None
        userinfo = _b64_urlsafe_nopad(f'{cipher}:{password}')
        params = []
        plugin = p.get('plugin')
        if plugin:
            plugin_parts = [str(plugin)]
            popts = p.get('plugin-opts') or {}
            if isinstance(popts, dict):
                for k, v in popts.items():
                    if isinstance(v, bool):
                        if v:
                            plugin_parts.append(str(k))
                    elif v is not None and v != '':
                        plugin_parts.append(f'{k}={v}')
            params.append(('plugin', ';'.join(plugin_parts)))
        q = _qs(params)
        return f'ss://{userinfo}@{host}:{port}' + (f'?{q}' if q else '') + f'#{name}'

    if typ == 'vmess':
        uuid = str(p.get('uuid') or '').strip()
        if not uuid:
            return None
        net = str(p.get('network') or 'tcp').lower()
        tls = 'tls' if _truthy(p.get('tls')) else ''
        sni = str(p.get('servername') or p.get('sni') or '')
        ws_host, ws_path, header_type = '', '', 'none'
        if net == 'ws':
            w = p.get('ws-opts') or {}
            ws_path = str(w.get('path') or '/')
            hdrs = w.get('headers') or {}
            ws_host = str(hdrs.get('Host') or hdrs.get('host') or sni or '')
        elif net == 'grpc':
            g = p.get('grpc-opts') or {}
            ws_path = str(g.get('grpc-service-name') or '')
        elif net == 'h2':
            h = p.get('h2-opts') or {}
            hosts = h.get('host') or []
            ws_host = str(hosts[0] if isinstance(hosts, list) and hosts else hosts)
            ws_path = str(h.get('path') or '/')
        elif net == 'http':
            h = p.get('http-opts') or {}
            paths = h.get('path') or ['/']
            ws_path = str(paths[0] if isinstance(paths, list) and paths else paths)
            hdrs = h.get('headers') or {}
            hosts = hdrs.get('Host') or []
            ws_host = str(hosts[0] if isinstance(hosts, list) and hosts else hosts)
            header_type = 'http'

        payload = {
            'v': '2',
            'ps': str(p.get('name') or 'vmess'),
            'add': str(p['server']),
            'port': str(port),
            'id': uuid,
            'aid': str(int(p.get('alterId', 0))),
            'scy': str(p.get('cipher') or 'auto'),
            'net': net,
            'type': header_type,
            'host': ws_host,
            'path': ws_path,
            'tls': tls,
            'sni': sni,
        }
        if p.get('alpn'):
            alpn = p['alpn']
            payload['alpn'] = ','.join(alpn) if isinstance(alpn, list) else str(alpn)
        if p.get('client-fingerprint'):
            payload['fp'] = str(p['client-fingerprint'])
        return 'vmess://' + _b64(json.dumps(payload, ensure_ascii=False, separators=(',', ':')))

    if typ == 'vless':
        uuid = str(p.get('uuid') or '').strip()
        if not uuid:
            return None
        net = str(p.get('network') or 'tcp').lower()
        params = [('encryption', 'none'), ('type', net)]
        reality = p.get('reality-opts')
        if isinstance(reality, dict) and reality.get('public-key'):
            params.append(('security', 'reality'))
            params.append(('pbk', reality.get('public-key')))
            if reality.get('short-id'):
                params.append(('sid', reality.get('short-id')))
        elif _truthy(p.get('tls')):
            params.append(('security', 'tls'))
        else:
            params.append(('security', 'none'))

        sni = p.get('servername') or p.get('sni')
        if sni:
            params.append(('sni', sni))
        if p.get('flow'):
            params.append(('flow', p['flow']))
        if p.get('client-fingerprint'):
            params.append(('fp', p['client-fingerprint']))
        if _truthy(p.get('skip-cert-verify')):
            params.append(('allowInsecure', '1'))
        if p.get('alpn'):
            alpn = p['alpn']
            params.append(('alpn', ','.join(alpn) if isinstance(alpn, list) else str(alpn)))

        if net == 'ws':
            w = p.get('ws-opts') or {}
            if w.get('path'):
                params.append(('path', w['path']))
            hdrs = w.get('headers') or {}
            whost = hdrs.get('Host') or hdrs.get('host')
            if whost:
                params.append(('host', whost))
        elif net == 'grpc':
            g = p.get('grpc-opts') or {}
            if g.get('grpc-service-name'):
                params.append(('serviceName', g['grpc-service-name']))
        elif net == 'h2':
            h = p.get('h2-opts') or {}
            if h.get('path'):
                params.append(('path', h['path']))
            hosts = h.get('host') or []
            if hosts:
                params.append(('host', hosts[0] if isinstance(hosts, list) else hosts))

        q = _qs(params)
        return f'vless://{urllib.parse.quote(uuid, safe="")}@{host}:{port}?{q}#{name}'

    if typ == 'trojan':
        pwd = str(p.get('password') or '')
        if not pwd:
            return None
        params = []
        sni = p.get('sni') or p.get('servername')
        if sni:
            params.append(('sni', sni))
            params.append(('peer', sni))
        if _truthy(p.get('skip-cert-verify')):
            params.append(('allowInsecure', '1'))
        if p.get('alpn'):
            alpn = p['alpn']
            params.append(('alpn', ','.join(alpn) if isinstance(alpn, list) else str(alpn)))
        if p.get('client-fingerprint'):
            params.append(('fp', p['client-fingerprint']))
        net = str(p.get('network') or 'tcp').lower()
        if net != 'tcp':
            params.append(('type', net))
        if net == 'ws':
            w = p.get('ws-opts') or {}
            if w.get('path'):
                params.append(('path', w['path']))
            hdrs = w.get('headers') or {}
            whost = hdrs.get('Host') or hdrs.get('host')
            if whost:
                params.append(('host', whost))
        elif net == 'grpc':
            g = p.get('grpc-opts') or {}
            if g.get('grpc-service-name'):
                params.append(('serviceName', g['grpc-service-name']))
        q = _qs(params)
        return f'trojan://{urllib.parse.quote(pwd, safe="")}@{host}:{port}' + (f'?{q}' if q else '') + f'#{name}'

    if typ == 'hysteria2':
        pwd = str(p.get('password') or '')
        if not pwd:
            return None
        params = []
        sni = p.get('sni') or p.get('servername')
        if sni:
            params.append(('sni', sni))
        if _truthy(p.get('skip-cert-verify')):
            params.append(('insecure', '1'))
        if p.get('obfs'):
            params.append(('obfs', p['obfs']))
        if p.get('obfs-password'):
            params.append(('obfs-password', p['obfs-password']))
        if p.get('ports'):
            params.append(('mport', p['ports']))
        q = _qs(params)
        return f'hysteria2://{urllib.parse.quote(pwd, safe="")}@{host}:{port}' + (f'?{q}' if q else '') + f'#{name}'

    if typ == 'hysteria':
        auth = str(p.get('auth-str') or p.get('auth_str') or p.get('auth') or '')
        if not auth:
            return None
        params = [('auth', auth)]
        sni = p.get('sni') or p.get('servername')
        if sni:
            params.append(('peer', sni))
        if _truthy(p.get('skip-cert-verify')):
            params.append(('insecure', '1'))
        if p.get('up'):
            params.append(('upmbps', re.sub(r'[^0-9]', '', str(p['up'])) or '50'))
        if p.get('down'):
            params.append(('downmbps', re.sub(r'[^0-9]', '', str(p['down'])) or '100'))
        if p.get('alpn'):
            alpn = p['alpn']
            params.append(('alpn', ','.join(alpn) if isinstance(alpn, list) else str(alpn)))
        if p.get('obfs'):
            params.append(('obfs', p['obfs']))
        q = _qs(params)
        return f'hysteria://{host}:{port}?{q}#{name}'

    if typ == 'http':
        user = str(p.get('username') or '')
        pwd = str(p.get('password') or '')
        auth_host = f'{user}:{pwd}@{host}:{port}' if (user or pwd) else f'{host}:{port}'
        params = []
        if _truthy(p.get('tls')):
            params.append(('tls', '1'))
            sni = p.get('sni') or p.get('servername')
            if sni:
                params.append(('peer', sni))
            if _truthy(p.get('skip-cert-verify')):
                params.append(('allowInsecure', '1'))
        q = _qs(params)
        return f'http://{_b64(auth_host)}' + (f'?{q}' if q else '') + f'#{name}'

    if typ == 'socks5':
        user = str(p.get('username') or '')
        pwd = str(p.get('password') or '')
        auth_host = f'{user}:{pwd}@{host}:{port}' if (user or pwd) else f'{host}:{port}'
        params = []
        if _truthy(p.get('tls')):
            params.append(('tls', '1'))
            sni = p.get('sni') or p.get('servername')
            if sni:
                params.append(('peer', sni))
        q = _qs(params)
        return f'socks://{_b64(auth_host)}' + (f'?{q}' if q else '') + f'#{name}'

    return None


def build_shadowrocket_sub(proxies):
    """生成 Base64 节点订阅文本，返回 (b64_text, converted_count, skipped_count)。"""
    uris = []
    skipped = 0
    for p in proxies:
        uri = proxy_to_uri(p)
        if uri:
            uris.append(uri)
        else:
            skipped += 1
    raw_text = '\n'.join(uris) + ('\n' if uris else '')
    return _b64(raw_text), len(uris), skipped


def build_shadowrocket_conf(routing, updated_at):
    """同步 routing.yaml 规则为 Shadowrocket 兼容 .conf 文件。"""
    default_route = routing.get('default_route', 'PROXY')
    lines = [
        f'# Shadowrocket 分流配置（自动同步自 routing.yaml）',
        f'# 更新时间: {updated_at}',
        '# 仅用于免费节点分流，关闭 Shadowrocket 连接后 iOS 会立即释放全部网络路由。',
        '',
        '[General]',
        'bypass-system = true',
        'skip-proxy = 192.168.0.0/16, 10.0.0.0/8, 172.16.0.0/12, 127.0.0.1, localhost, *.local',
        'bypass-tun = 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16',
        'dns-server = 223.5.5.5, 119.29.29.29',
        'ipv6 = false',
        'prefer-ipv6 = false',
        'update-url = ',
        '',
        '[Rule]',
        '# 局域网直连',
        'IP-CIDR,127.0.0.0/8,DIRECT,no-resolve',
        'IP-CIDR,10.0.0.0/8,DIRECT,no-resolve',
        'IP-CIDR,172.16.0.0/12,DIRECT,no-resolve',
        'IP-CIDR,192.168.0.0/16,DIRECT,no-resolve',
        '',
        '# PikPak 相关域名（Shadowrocket 下走当前选中/自动测速的 PROXY 节点）',
    ]
    for d in routing.get('pikpak_domains', []):
        lines.append(f'DOMAIN-SUFFIX,{d},PROXY')
    for kw in routing.get('pikpak_keywords', []):
        lines.append(f'DOMAIN-KEYWORD,{kw},PROXY')

    lines.append('')
    lines.append('# 显式代理域名（Comfy / Google / Cloudflare / OpenAI 等）')
    for d in routing.get('proxy_domains', []):
        lines.append(f'DOMAIN-SUFFIX,{d},PROXY')

    lines.extend([
        '',
        '# 国内直连',
        'DOMAIN-SUFFIX,cn,DIRECT',
        'GEOIP,CN,DIRECT',
        '',
        '# 兜底规则',
        f'FINAL,{default_route}',
        '',
    ])
    return '\n'.join(lines)


# ---------- 8. 轻量静态状态页（供 GitHub Pages 使用） ----------

def build_status_html(meta):
    proto_rows = ' · '.join(f'{k}: {v}' for k, v in sorted(meta['protocols'].items()))
    return f"""<!doctype html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>免费节点移动端订阅</title>
<style>
*{{box-sizing:border-box;margin:0;padding:0}}
body{{background:#0f1115;color:#e6e8ee;font:14px/1.6 -apple-system,"PingFang SC",sans-serif;padding:24px 16px;max-width:640px;margin:0 auto}}
h1{{font-size:18px;margin-bottom:14px;color:#7dd3fc}}
.card{{background:#161b24;border:1px solid #232a38;border-radius:12px;padding:16px;margin-bottom:14px}}
.kv{{font-size:13px;color:#9aa3b2;margin-bottom:6px}}
.kv b{{color:#e6e8ee}}
.row{{display:flex;gap:8px;align-items:center;margin-top:10px;flex-wrap:wrap}}
code{{background:#0b0e13;border:1px solid #232a38;border-radius:6px;padding:4px 8px;font-size:12px;color:#86efac;word-break:break-all;flex:1}}
button{{background:#2563eb;color:#fff;border:none;border-radius:7px;padding:6px 12px;font-size:12px;cursor:pointer}}
button:active{{opacity:.8}}
.tip{{font-size:12px;color:#fbbf24;margin-top:8px}}
</style></head><body>
<h1>⚡ 免费节点移动端订阅</h1>
<div class="card">
  <div class="kv">最近更新（北京时间）：<b>{meta['updated_at']}</b></div>
  <div class="kv">Karing / Clash 节点数：<b>{meta['clash_nodes']}</b>（约 {meta['sizes_kb']['karing-clash.yaml']} KB）</div>
  <div class="kv">Shadowrocket 节点数：<b>{meta['shadowrocket_nodes']}</b>（约 {meta['sizes_kb']['shadowrocket.txt']} KB）</div>
  <div class="kv">协议分布：<b>{proto_rows or '无'}</b></div>
  <div class="tip">所有自动测速组均已设为 lazy 按需测速，每次更新仅消耗约 0.03~0.5 MB 流量。</div>
</div>
<div class="card">
  <div class="kv"><b>1. Karing（推荐，原生含 AUTO / PIKPAK 分流，与其他代理 App 物理隔离）</b></div>
  <div class="row"><code id="u-karing">karing-clash.yaml</code><button onclick="cp('u-karing')">复制链接</button></div>
</div>
<div class="card">
  <div class="kv"><b>2. Shadowrocket 节点订阅（Base64）</b></div>
  <div class="row"><code id="u-sr">shadowrocket.txt</code><button onclick="cp('u-sr')">复制链接</button></div>
  <div class="kv" style="margin-top:12px"><b>3. Shadowrocket 分流规则（可选）</b></div>
  <div class="row"><code id="u-conf">shadowrocket.conf</code><button onclick="cp('u-conf')">复制链接</button></div>
</div>
<script>
const base = location.href.replace(/[^/]*$/, '');
['u-karing','u-sr','u-conf'].forEach(id => {{
  const el = document.getElementById(id);
  el.textContent = base + el.textContent;
}});
function cp(id) {{
  const text = document.getElementById(id).textContent;
  navigator.clipboard.writeText(text).then(() => alert('已复制：\\n' + text));
}}
</script></body></html>
"""


# ---------- 主流程 ----------

def build(args):
    routing = load_routing(args.routing)
    tz_cn = datetime.timezone(datetime.timedelta(hours=8))
    updated_at = datetime.datetime.now(tz_cn).strftime('%Y-%m-%d %H:%M:%S +08:00')

    print('[1/5] 获取候选节点源…')
    if args.input_yaml:
        with open(args.input_yaml, 'rb') as f:
            raw_blobs = [(os.path.basename(args.input_yaml), f.read())]
        print(f'  使用本地输入文件: {args.input_yaml}')
    else:
        raw_blobs = fetch_sources(routing, use_mirror=args.use_mirror)
    if not raw_blobs:
        raise BuildError('所有订阅源均拉取失败，终止构建（保留线上旧订阅）')

    print('[2/5] 解析、过滤并联合去重…')
    candidates, parse_stats = parse_and_dedup(raw_blobs, routing)
    if len(candidates) < args.min_nodes:
        raise BuildError(f'有效候选节点过少（{len(candidates)} < {args.min_nodes}），终止构建')

    mihomo_bin = None
    if not (args.skip_probe and args.skip_validate):
        mihomo_bin = find_mihomo(args.mihomo)
        if not mihomo_bin:
            raise BuildError('未找到可执行的 mihomo（请通过 --mihomo 指定或安装到 PATH）')
    mmdb_path = find_mmdb(args.mmdb)

    with tempfile.TemporaryDirectory(prefix='proxykit-mobile-') as tmp_dir:
        prepare_workdir(tmp_dir, mmdb_path)

        if mihomo_bin:
            candidates = sanitize_proxies_with_mihomo(mihomo_bin, tmp_dir, candidates)
            if len(candidates) < args.min_nodes:
                raise BuildError(f'清理畸形节点后数量不足（{len(candidates)} < {args.min_nodes}）')

        comfy, pikpak = {}, {}
        if args.skip_probe:
            print('[3/5] 已跳过云端测活（--skip-probe）')
        else:
            print('[3/5] 云端临时 mihomo 分块测活（淘汰死节点）…')
            comfy, pikpak = probe_nodes(mihomo_bin, tmp_dir, candidates, routing, chunk_size=args.chunk_size)
            alive_count = len(set(comfy.keys()) | set(pikpak.keys()))
            if alive_count < args.min_nodes:
                raise BuildError(f'测活可用节点太少（{alive_count} < {args.min_nodes}），终止构建以保护旧订阅')

        print(f'[4/5] 多样性精选（上限 {args.limit}，同 /24 网段限额 {args.max_per_subnet}）…')
        selected = select_diverse_nodes(
            candidates, comfy, pikpak,
            limit=args.limit,
            max_per_subnet=args.max_per_subnet,
        )
        if len(selected) < args.min_nodes:
            raise BuildError(f'精选后节点数不足（{len(selected)} < {args.min_nodes}）')

        buckets = len({_subnet_bucket(p['server']) for p in selected})
        proto_counts = dict(Counter(p['type'] for p in selected))
        print(f'  选中 {len(selected)} 个节点，覆盖 {buckets} 个不同网段/主机，协议分布: {proto_counts}')

        print('[5/5] 生成并校验移动端订阅产物…')
        clash_cfg = build_karing_clash_config(selected, routing)
        clash_header = (
            f'# Karing / Clash 移动端自动订阅（由 lib/build_mobile_sub.py 生成）\n'
            f'# 更新时间: {updated_at} | 节点数: {len(selected)} | 自动测速均为 lazy 按需触发\n'
        )
        clash_text = clash_header + yaml.safe_dump(clash_cfg, allow_unicode=True, sort_keys=False)

        tmp_clash = os.path.join(tmp_dir, 'karing-clash.yaml')
        with open(tmp_clash, 'w', encoding='utf-8') as f:
            f.write(clash_text)

        if not args.skip_validate:
            ok, out = validate_yaml_with_mihomo(mihomo_bin, tmp_dir, tmp_clash)
            if not ok:
                raise BuildError(f'生成的 karing-clash.yaml 未通过 mihomo -t 校验：\n{out}')
            print('  ✅ karing-clash.yaml 通过 mihomo -t 校验')

        sr_b64, sr_ok, sr_skip = build_shadowrocket_sub(selected)
        if sr_ok < min(args.min_nodes, len(selected)):
            raise BuildError(f'Shadowrocket 可转换节点过少（{sr_ok}）')
        sr_conf = build_shadowrocket_conf(routing, updated_at)
        print(f'  ✅ shadowrocket.txt 生成完成（{sr_ok} 个节点，跳过 {sr_skip} 个不支持 URI 节点）')

        os.makedirs(args.out, exist_ok=True)
        files_to_write = {
            'karing-clash.yaml': clash_text,
            'shadowrocket.txt': sr_b64 + '\n',
            'shadowrocket.conf': sr_conf,
        }
        sizes_kb = {}
        for fname, content in files_to_write.items():
            fpath = os.path.join(args.out, fname)
            tmp_f = fpath + '.new'
            with open(tmp_f, 'w', encoding='utf-8') as f:
                f.write(content)
            os.replace(tmp_f, fpath)
            sizes_kb[fname] = round(os.path.getsize(fpath) / 1024.0, 1)

        meta = {
            'updated_at': updated_at,
            'parse_stats': parse_stats,
            'probe': {
                'skipped': bool(args.skip_probe),
                'comfy_alive': len(comfy),
                'pikpak_alive': len(pikpak),
                'both_alive': len(set(comfy.keys()) & set(pikpak.keys())),
            },
            'clash_nodes': len(selected),
            'shadowrocket_nodes': sr_ok,
            'shadowrocket_skipped': sr_skip,
            'distinct_subnets': buckets,
            'protocols': proto_counts,
            'sizes_kb': sizes_kb,
        }
        meta_path = os.path.join(args.out, 'meta.json')
        with open(meta_path + '.new', 'w', encoding='utf-8') as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
            f.write('\n')
        os.replace(meta_path + '.new', meta_path)

        html_path = os.path.join(args.out, 'index.html')
        with open(html_path + '.new', 'w', encoding='utf-8') as f:
            f.write(build_status_html(meta))
        os.replace(html_path + '.new', html_path)

        # GitHub Pages 禁止 Jekyll 解析下划线文件
        with open(os.path.join(args.out, '.nojekyll'), 'w', encoding='utf-8') as f:
            f.write('')

        print(f'✅ 构建完成！产物目录: {args.out}')
        for fname, sz in sizes_kb.items():
            print(f'   - {fname:<20} {sz:>6.1f} KB')
        return 0


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='构建 iPhone 独立云端免费节点订阅（Karing + Shadowrocket）')
    parser.add_argument('--routing', default=DEFAULT_ROUTING, help='routing.yaml 路径')
    parser.add_argument('--out', default=DEFAULT_OUT, help='输出目录（默认 dist/）')
    parser.add_argument('--mihomo', default=None, help='mihomo 二进制路径')
    parser.add_argument('--mmdb', default=None, help='country.mmdb 路径')
    parser.add_argument('--limit', type=int, default=80, help='最多保留节点数（默认 80）')
    parser.add_argument('--max-per-subnet', type=int, default=4, help='同 /24 网段第一轮最大保留数（默认 4）')
    parser.add_argument('--min-nodes', type=int, default=5, help='最低有效节点数，不足则失败退出（默认 5）')
    parser.add_argument('--chunk-size', type=int, default=100, help='临时测活单组分块大小（默认 100）')
    parser.add_argument('--use-mirror', action='store_true', help='优先通过 routing.yaml 的 mirror 拉取订阅源')
    parser.add_argument('--input-yaml', default=None, help='使用本地节点 YAML 文件代替线上拉取（测试用）')
    parser.add_argument('--skip-probe', action='store_true', help='跳过 mihomo 测活（离线测试用）')
    parser.add_argument('--skip-validate', action='store_true', help='跳过 mihomo -t 校验')
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        return build(args)
    except BuildError as e:
        print(f'❌ {e}', file=sys.stderr)
        return 1
    except Exception as e:
        print(f'❌ 未预期异常: {e}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
