// 上传文件到 ModelScope（Git LFS 通道），由 tsxc-github/modelscope-uploader 仓库的 cli/upload.mjs 原样内置（零依赖）。
// 用法: node ci/modelscope_upload.mjs <文件> [仓库内路径] [--api URL] [--key KEY]
// 大文件上传脚本（方案 A）：字节流完全不经过 Cloudflare Worker。
//   1) 流式计算 sha256（不占内存）
//   2) POST /api/upload-intent 拿 LFS 签名凭据
//   3) 流式 PUT 字节到 lfs.modelscope.cn（任意大小）
//   4) POST /api/commit 提交 LFS 指针
// 零依赖，仅用 Node 内置模块。
//
// 用法：
//   node cli/upload.mjs <文件> [仓库内路径] [--branch master] [--api https://slimevr-lfs.xxx.workers.dev] [--key <UPLOAD_API_KEY>]
//   例：node cli/upload.mjs big.zip raw/
//   环境变量：API_BASE 可代替 --api
import { createReadStream, statSync } from 'node:fs';
import { createHash } from 'node:crypto';
import https from 'node:https';
import http from 'node:http';

const UA = 'git-lfs/3.5.1 (GitHub; windows amd64; go 1.21.7; git e237bb3a)';

function usage() {
  console.error('用法: node cli/upload.mjs <文件> [仓库内路径] [--branch master] [--api URL] [--key KEY]');
  process.exit(2);
}

function parseArgs(argv) {
  const out = { path: '' };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--branch') out.branch = argv[++i];
    else if (a === '--api') out.api = argv[++i];
    else if (a === '--key') out.key = argv[++i];
    else if (a.startsWith('--')) usage();
    else if (!out.file) out.file = a;
    else out.path = out.path ? `${out.path}/${a}` : a;
  }
  return out;
}

// 流式计算 sha256，边读边算
function sha256File(file) {
  return new Promise((resolve, reject) => {
    const hash = createHash('sha256');
    const stream = createReadStream(file);
    stream.on('data', (c) => hash.update(c));
    stream.on('end', () => resolve(hash.digest('hex')));
    stream.on('error', reject);
  });
}

// 流式 PUT（带 Content-Length，按块发送，可传任意大小文件）
function putStream(urlStr, headers, filePath, totalSize, onProgress) {
  return new Promise((resolve, reject) => {
    const u = new URL(urlStr);
    const lib = u.protocol === 'https:' ? https : http;
    const req = lib.request(
      u,
      {
        method: 'PUT',
        headers: { ...headers, 'Content-Length': totalSize, 'User-Agent': UA },
      },
      (res) => {
        res.resume();
        res.on('end', () => (res.statusCode >= 200 && res.statusCode < 300 ? resolve(res.statusCode) : reject(new Error(`PUT 失败 HTTP ${res.statusCode}`))));
      }
    );
    req.on('error', reject);
    const stream = createReadStream(filePath);
    let sent = 0;
    stream.on('data', (c) => {
      sent += c.length;
      onProgress && onProgress(sent, totalSize);
    });
    stream.pipe(req);
  });
}

async function apiJson(base, path, body, key) {
  const res = await fetch(`${base.replace(/\/+$/, '')}${path}`, {
    method: 'POST',
    headers: { 'content-type': 'application/json', ...(key ? { 'x-api-key': key } : {}) },
    body: JSON.stringify(body),
  });
  const text = await res.text();
  let data;
  try {
    data = JSON.parse(text);
  } catch {
    throw new Error(`API ${path} 响应非 JSON (HTTP ${res.status}): ${text.slice(0, 200)}`);
  }
  if (!res.ok || !data.ok) throw new Error(`API ${path} 失败 (HTTP ${res.status}): ${data.error || JSON.stringify(data)}`);
  return data;
}

// 剥离 hop-by-hop 头（fetch/Node http 不允许设置）
function sanitizeHeaders(header) {
  const out = {};
  for (const [k, v] of Object.entries(header || {})) {
    const lk = k.toLowerCase();
    if (lk === 'transfer-encoding' || lk === 'connection' || lk === 'content-length') continue;
    out[k] = v;
  }
  return out;
}

const args = parseArgs(process.argv.slice(2));
if (!args.file) usage();

const api = args.api || process.env.API_BASE || 'http://127.0.0.1:8787';
const filePath = args.file;
const fileName = filePath.split(/[\\/]/).pop();
const basePath = (args.path || '').replace(/^\/+|\/+$/g, '');
const targetPath = basePath ? `${basePath}/${fileName}` : fileName;
const branch = args.branch || 'master';
const size = statSync(filePath).size;
if (size <= 0) {
  console.error('文件为空');
  process.exit(1);
}

console.log(`文件: ${filePath} (${(size / 1024 / 1024).toFixed(2)} MB) → ${api}/api/upload-intent`);
console.log('计算 sha256（流式）…');
const oid = await sha256File(filePath);
console.log('oid:', oid);

const intent = await apiJson(api, '/api/upload-intent', { path: targetPath, size, oid, branch }, args.key);
console.log(`凭据已获取（uploaded=${intent.uploaded}，有效期 ${intent.expires_at || '未知'}）`);

if (intent.uploaded) {
  console.log('直传 LFS 对象（流式）…');
  const headers = sanitizeHeaders(intent.header);
  let lastPct = -1;
  await putStream(intent.href, headers, filePath, size, (sent, total) => {
    const pct = Math.floor((sent / total) * 100);
    if (pct >= lastPct + 10 || pct === 100) {
      lastPct = pct;
      console.log(`  ${pct}% (${(sent / 1024 / 1024).toFixed(1)}/${(total / 1024 / 1024).toFixed(1)} MB)`);
    }
  });
  console.log('LFS 对象上传完成');
}

console.log('提交指针（/api/commit）…');
const commit = await apiJson(api, '/api/commit', { path: targetPath, size, oid, branch }, args.key);

console.log('\n✔ 上传成功');
console.log('直链:', commit.url);
console.log('提交:', commit.commit);
