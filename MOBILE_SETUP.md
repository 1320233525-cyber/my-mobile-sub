# iPhone 独立免费节点订阅配置指南（Karing + Shadowrocket）

本方案利用免费 **GitHub Actions** 每 4 小时自动拉取 `routing.yaml` 中的免费节点源，云端用 Linux 版 `mihomo` 淘汰死节点并按同网段限额做多样性精选（默认保留最多 80 个），同时生成 **Karing（完整 Clash 规则）** 和 **Shadowrocket（Base64 节点 + 分流规则）** 订阅。**Mac 关机状态下 iPhone 也可独立更新与使用。**

---

## 一、与其他干净代理软件的隔离与释放（必读）

如果你手机上还有对 IP 干净度要求高的**付费/限额代理软件**，请务必遵循以下三条原则：

### 1. 强烈建议「分 App 物理隔离」
- **推荐组合**：
  - **免费节点 → 装在免费的 `Karing` 里**（且原生完整支持你 `routing.yaml` 里的 `AUTO` / `FALLBACK` / `PIKPAK` 分流组）。
  - **干净限额节点 → 留在你原本的 `Shadowrocket`（或其他付费代理 App）里**。
- **为什么这样最干净？**
  1. iOS 系统内核（`NEPacketTunnelProvider`）**同一时刻只允许一个 VPN 通道生效**。
  2. 当你关闭 Karing 再开启你的干净代理 App 时，iOS 会**强制销毁 Karing 的虚拟网卡、路由表和 DNS 接管**，不会像桌面端那样残留系统代理或环境变量。
  3. 两个 App 物理分开，永远不会发生「手滑点错节点」或「自动测速把干净请求切到免费脏 IP」的事故。
  4. 本方案生成的 `karing-clash.yaml` **刻意不写入桌面端 `tun` / `fake-ip` / `mixed-port` 覆盖配置**，让 Karing 完全按 iOS 原生 VPN 生命周期干净接管与释放。

### 2. 必须关闭免费代理 App 的「按需连接」
- 在 iPhone `设置 → 通用 → VPN 与设备管理 → VPN` 中，点开 **Karing**（或免费代理配置）右侧的 `ⓘ`，确认 **「按需连接（Connect On Demand）」为关闭状态**。
- 避免它在网络切换时自动拉起，抢占干净代理的 VPN 槽位。

### 3. 切回干净代理后的防连接复用提示
- 关闭免费代理 → 打开干净代理后，如果某个对风控极敏感的 App（如支付、银行、高风控账号）之前在免费代理下已经打开过，建议**上滑关闭该目标 App 再重新打开**，强制断开旧 TCP 长连接并刷新该 App 内部 DNS 缓存，确保 100% 走新干净出口 IP。

> 如果你坚持只用 **Shadowrocket** 而不装 Karing：请把免费订阅单独作为一个独立订阅分组，**关闭全局跨组自动切换/故障转移**，使用完手动切回干净节点并重连一次开关。

---

## 二、流量消耗说明（极省限额流量）

如果你通过限额付费代理去刷新免费节点订阅，每次流量极低：

- **拉取订阅文件本身**：
  - `karing-clash.yaml`：约 **20 ~ 40 KB**
  - `shadowrocket.txt`：约 **10 ~ 20 KB**
  - `shadowrocket.conf`：约 **2 KB**
  - 每次更新订阅总下载量 **不到 0.05 MB**。
- **手机端延迟测速**：
  - 所有自动测速组（`AUTO`、`FALLBACK`、`PIKPAK`）已全部配置为 **`lazy: true`**（按需测速），空闲或未访问对应网站时**不会在后台偷跑流量**。
  - 即使对 80 个节点手动全量测一次连通性，总消耗也只有约 **0.2 ~ 0.5 MB**。
- **建议设置**：把手机 App 的订阅自动更新频率设为 **6～12 小时** 或 **手动刷新**，不要设为每分钟/每小时自动刷新。

---

## 三、部署到 GitHub（只需操作一次，约 3 分钟）

> **安全提醒**：请**不要**把整个本地 `代理工具` 文件夹直接推送到公开仓库（里面包含 56MB `mihomo` 二进制、运行日志、历史备份和含本机用户名的 `proxyctl`）。请使用下方自带的导出脚本，只推送 5 个干净文件。

### 第 1 步：在 GitHub 新建一个公开仓库
1. 登录 GitHub，点击右上角 `+` → `New repository`。
2. 仓库名例如 `my-mobile-sub`，可见性选 **Public**（公开仓库免费享有无限 GitHub Actions 分钟数、免费 GitHub Pages 及国内加速镜像；仓库内只有公开免费节点源和通用域名分流规则，不含任何个人账号密码）。
3. 不要勾选 README / .gitignore，直接点击 `Create repository`。

### 第 2 步：一键导出干净文件并推送
在 Mac 终端中进入本工具目录执行：

```bash
bash scripts/prepare_cloud_repo.sh
```

脚本会把干净的 5 个文件导出到同级目录 `../proxykit-mobile-cloud` 并自动检查无本机路径/用户名泄露。然后按终端提示推送到你刚建的仓库：

```bash
cd "../proxykit-mobile-cloud"
git init -b main
git add .
git commit -m "feat: init mobile auto subscription"
git remote add origin https://github.com/<你的GitHub用户名>/<你的仓库名>.git
git push -u origin main
```

### 第 3 步：确认 Actions 首次构建成功
1. 打开你的 GitHub 仓库 → 点击顶部 **Actions** 标签页。
2. 你会看到 `Update Mobile Subscriptions` 正在运行（也可以点左侧该工作流 → 右上角 `Run workflow` 手动触发一次）。
3. 等待约 1～2 分钟变绿 ✅ 后，仓库里会自动生成一个独立的 `subs` 分支（每次自动覆盖为单提交，永远不膨胀仓库体积）。

### 第 4 步：开启 GitHub Pages（推荐，国内直连最稳）
1. 进入仓库 **Settings → Pages**。
2. `Build and deployment` → `Source` 选 **Deploy from a branch**。
3. `Branch` 选 **`subs`**，目录选 **`/(root)`**，点 **Save**。
4. 等 1 分钟后刷新页面，访问：
   `https://<你的GitHub用户名>.github.io/<你的仓库名>/`
   即可看到状态页和一键复制按钮！

---

## 四、可用的订阅链接对照（断网/无代理也能拉取）

将下方 `<USER>` 和 `<REPO>` 替换为你的 GitHub 用户名和仓库名：

| 通道 | 特点 | Karing 完整配置链接 | Shadowrocket 节点订阅链接 |
| :--- | :--- | :--- | :--- |
| **GitHub Pages（首选）** | 官方托管、无第三方依赖、国内通常直连可用 | `https://<USER>.github.io/<REPO>/karing-clash.yaml` | `https://<USER>.github.io/<REPO>/shadowrocket.txt` |
| **gh-proxy 镜像（备用 1）** | 实时无缓存、国内直连 | `https://gh-proxy.com/https://raw.githubusercontent.com/<USER>/<REPO>/subs/karing-clash.yaml` | `https://gh-proxy.com/https://raw.githubusercontent.com/<USER>/<REPO>/subs/shadowrocket.txt` |
| **jsDelivr CDN（备用 2）** | 全球 CDN、国内直连快（可能有短时缓存） | `https://cdn.jsdelivr.net/gh/<USER>/<REPO>@subs/karing-clash.yaml` | `https://cdn.jsdelivr.net/gh/<USER>/<REPO>@subs/shadowrocket.txt` |
| **GitHub Raw（走代理时）** | 经代理直连实时更新 | `https://raw.githubusercontent.com/<USER>/<REPO>/subs/karing-clash.yaml` | `https://raw.githubusercontent.com/<USER>/<REPO>/subs/shadowrocket.txt` |

Shadowrocket 分流规则（可选）：将上面链接末尾文件名改为 `shadowrocket.conf` 即可。

---

## 五、iPhone 客户端配置步骤

### 方式 A：Karing（强烈推荐，物理隔离 + 完整分流）
1. App Store 安装免费版 **Karing**。
2. 打开 Karing → **添加配置（Add Profile）** → 选择 **订阅链接**。
3. 粘贴上面的 `karing-clash.yaml` 链接，名称填「免费节点」，建议关闭高频自动更新或设为 **6～12 小时**。
4. 节点加载完成后，选定该配置并开启连接：
   - 策略组 `PROXY` 默认选 **`AUTO`**（按需自动挑最快节点）；如果某个免费节点中途断流，可切 **`FALLBACK`** 或手动点「测速」挑延迟最低的节点。
   - 访问 **PikPak** 时会自动走 **`PIKPAK`** 专属测速组（`lazy: true`，平时不访问 PikPak 零额外流量）。
   - 国内 `.cn` 与 `GEOIP,CN` 自动直连。
5. 用完直接关掉 Karing 总开关，即可干净切回你的付费代理 App。

### 方式 B：Shadowrocket（已有 App 直接用）
1. **导入节点订阅**：
   - 打开 Shadowrocket → 右上角 `+` → 类型选 **Subscribe（订阅）**。
   - `URL` 填入上面的 `shadowrocket.txt` 链接，备注填「免费节点」，保存。
   - 建议在订阅设置中关闭高频自动更新，需要时下拉刷新即可。
2. **（可选）导入同款分流规则**：
   - 底部切到 **配置（Config）** → 右上角 `+` → 粘贴 `shadowrocket.conf` 链接下载。
   - 点击刚下载的配置文件 → 选择 **使用配置**。
3. **快速挑可用节点**：
   - 回到首页，点击「免费节点」分组右侧的测速按钮（或首页「连通性测试」），几秒内即可筛出当前国内网络下延迟最低的可用节点并连接。
   - **隔离提醒**：切回你的干净付费节点前，先确保选中付费节点（不要开启跨组随机/负载均衡），断开重连一次开关更稳妥。

---

## 六、后续如何更新分流规则或新增免费源

以后如果你在 Mac 上修改了本项目的 `routing.yaml`（比如加了新的免费订阅源或新的分流域名），只需要再跑一次：

```bash
bash scripts/prepare_cloud_repo.sh
cd "../proxykit-mobile-cloud"
git add routing.yaml
git commit -m "chore: sync routing.yaml"
git push
```

GitHub Actions 会在收到 push 后自动重新构建并发布最新手机订阅。
