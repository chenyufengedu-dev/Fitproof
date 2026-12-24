# FitProof 部署手册（单台云服务器）

目标：一台 Linux 服务器（如阿里云 ECS 2 核 4G、Ubuntu 22.04）上同时跑
**nginx（入口，80 端口）→ Next 前端（3000）+ Python 后端（8000）**，用户只访问 `http://服务器IP`。

```
浏览器 ──► nginx :80
              ├─ /api/share-poster  ──► Next  :3000   （分享长图在 Next 里生成）
              ├─ /api/*             ──► FastAPI :8000 （视频分析、核验、答疑）
              └─ 其余               ──► Next  :3000   （页面）
```

前后端同一个地址，浏览器不会遇到跨域问题。

---

## 一、服务器准备（只做一次）

```bash
sudo apt update
sudo apt install -y nginx ffmpeg python3-pip python3-venv git
# Node.js 20
curl -fsSL https://deb.nodesource.com/setup_20.x | sudo -E bash -
sudo apt install -y nodejs
sudo npm install -g pm2          # 进程保活：崩了自动拉起、开机自启
```

安全组放行 **80**（以及 SSH 22）。没有备案时纯 IP 访问 80 端口可能被限制，可改用 8080 并同样放行。

## 二、拉代码

```bash
cd /opt && sudo git clone https://github.com/chenyufengedu-dev/fitproof.git && cd fitproof
```

以下不在 git 里的东西需要从本机单独上传（如用 `scp`）：
- `backend/.env`（密钥，见第三步）
- 文献全文（可选，有版权，只给有权限的人）：`git clone https://github.com/chenyufengedu-dev/fitproof-evidence.git backend/evidence/private`。没有它时只查结论库，不补查原文
- `backend/evidence/cache/`（向量缓存，可选；不传则首次启动时自动重新计算，需几分钟）

## 三、后端

```bash
cd /opt/fitproof/backend
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt      # 线上不装 Whisper，语音转写走阿里云
cp .env.example .env && nano .env    # 填密钥和下面这些
```

`.env` 线上必填/建议项：

```
DEEPSEEK_API_KEY=...
TIKHUB_TOKEN=...
DASHSCOPE_API_KEY=...
ASR_PROVIDER=dashscope
TRUST_PROXY=1                         # 在 nginx 后面，限流才能拿到用户真实 IP
ALLOWED_ORIGINS=http://你的服务器IP
# 国内服务器下载 embedding 模型用镜像
HF_ENDPOINT=https://hf-mirror.com
# 可选：专家复核页口令（不设则复核功能关闭）
# CONTRIB_ADMIN_TOKEN=一串足够长的随机字符
```

限流默认值（每个 IP 每 10 分钟最多分析 6 个视频、60 次核验/答疑；全站每天 300 / 3000 次）在 `.env.example` 里有说明，按额度调整。

启动（**单进程**，限流和缓存都在进程内存里）：

```bash
pm2 start ".venv/bin/python -m uvicorn main:app --host 127.0.0.1 --port 8000" --name fitproof-api
```

启动日志出现 `[startup] 证据库 embedding 预热完成` 才算就绪（约 20–30 秒）。

## 四、前端

```bash
cd /opt/fitproof/frontend
npm ci
npx playwright install --with-deps chromium     # 分享长图要用的浏览器
echo "NEXT_PUBLIC_API_URL=http://你的服务器IP" > .env.local   # build 时写进前端，改了要重新 build
npm run build
pm2 start "npm start -- -p 3000 -H 127.0.0.1" --name fitproof-web
pm2 save && pm2 startup          # 按提示执行一行命令，实现开机自启
```

## 五、nginx

`/etc/nginx/sites-available/fitproof`：

```nginx
server {
    listen 80;
    server_name _;
    client_max_body_size 200m;          # 上传视频上限，与后端 UPLOAD_MAX_MB 一致

    location /api/share-poster {
        proxy_pass http://127.0.0.1:3000;
        proxy_read_timeout 60s;
    }

    location /api/ {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_buffering off;            # SSE 流式核验必须关缓冲
        proxy_read_timeout 300s;        # 视频分析可能要 1–2 分钟
    }

    location / {
        proxy_pass http://127.0.0.1:3000;
        proxy_set_header Host $host;
    }
}
```

```bash
sudo ln -s /etc/nginx/sites-available/fitproof /etc/nginx/sites-enabled/
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t && sudo systemctl reload nginx
```

## 六、验证

```bash
curl http://127.0.0.1:8000/api/health        # {"ok":true}
curl -I http://你的服务器IP                    # 200
```

浏览器打开 `http://你的服务器IP`：先点「用样例数据」看完整流程（不消耗额度），再粘一条真实抖音链接试一次。

## 七、更新版本

```bash
cd /opt/fitproof && git pull
cd backend && . .venv/bin/activate && pip install -r requirements.txt && pm2 restart fitproof-api
cd ../frontend && npm ci && npm run build && pm2 restart fitproof-web
```

## 只想挂一个能演示的前端

只做第四步（`.env.local` 不写 `NEXT_PUBLIC_API_URL`）+ nginx 只保留 `location /`。这时「用样例数据」完整可用，真实链接分析和知识库不可用。
