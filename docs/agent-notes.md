# b站视频下载 · Agent 笔记（项目知识库）

> 从 mmx agent/user 记忆迁入的项目级事实，2026-11-24 整理。
> 入口文档是仓库根 AGENTS.md；本文件是逐条原始记录，按主题分节，改动相关模块前先读对应小节。
> 版本流水查 CHANGELOG.md，待办与需求查 docs/BACKLOG.md、docs/REQUIREMENTS.md。

## S1 架构与链路（解析、播放 token、直连 API）

### b站下载:代际 ≠ 账号——任务绑定不能用 generation(2026-11-30 TECH-15)

- **坑**:`generation` 在**同一账号重新登录**时也会推进(重新扫码、指纹升级、切换来源三种路径都会 `previous_generation + 1`,同 incarnation)。拿含代际的键绑定下载任务,用户重新扫一次码,排队中的任务就会因为「代际变了」集体失败——**而账号根本没变**,用新拿到的同一账号凭据下载完全正常。
- **口径**:任务归属用**账号绑定键** `source|fingerprint|incarnation`(不含代际);缓存命名空间用**含代际的完整键**;匿名态也要有**身份标记键**(否则「第 2 代匿名」与「第 5 代匿名」共用一个不带身份的槽位,旧账号的结果就落进去了)。三个概念别混。
- **旧数据兼容**:任务没有绑定字段 → 视为有效。「上下文未知」不等于「上下文已变」——否则所有历史任务在下一次升级后集体失败。当前上下文读不到时也判有效(读状态失败 ≠ 账号变了,宁可放行也不因一次状态读取抖动判死)。
- **前端同理**:只清关注态缓存不够,在途请求返回后仍会写回旧账号的状态;慢响应落地前必须核对 `incarnation+generation`。
- 适用:任何「按代际隔离缓存」与「按账号绑定任务」并存的地方。


### b站下载:轻路径的三处口径陷阱(2026-11-30 TECH-06)

- **BV 正则必须锚主机名**:批量轻路径只认「纯视频链接」,正则要锚在 `bilibili.com/video/BV+10位`。不能照抄 `extras.bvid_from_url` 的全文搜 BV——那是「已下载判定」的宽松口径,别处用没问题,拿来做「这是不是一个纯视频链接」的判断就会把收藏夹/合集链接也当成视频。
- **缓存键必须带「种类」**:多 P 摘要与单 P 清晰度是两种结果,键里没有种类就会互相覆盖。另外 `context=None` 要按「环境当前上下文」算键,否则 `/api/parse`(请求绑定上下文)与 `/api/download`(当前上下文)永远命中不了同一份。
- **两条路径的标题口径必须一致**:轻路径用 `view.pages[].part`,yt-dlp 给的是「视频标题 pNN 分P名」。口径漂移的话,同一个视频在两条路径下的批量列表标题会跳变,用户能直接看出来。真实对比(2026-11-30):yt-dlp 对 `BV1rt411V7ZH` 给出「【LLSIF国服】…录像合集 p01 幼年果」,轻路径最初只给「幼年果」。
- **并发闸的顺序**:先 `governor.wait("media")` 再抢闸门。反过来的话,冷却期内的请求会先占着闸门,闸门被「本来就要失败」的请求占满。
- 实测收益:轻路径 0.43 秒/个 vs yt-dlp 完整提取约 2.5 秒/个(快 5.8 倍);100 个链接从约 4–5 分钟降到约 43 秒。


### b站下载:额度型防死循环必须再叠一层时间窗冷却(2026-11-30 TECH-10)

- 规则:播放器的「自动恢复」原来只有次数额度(2 次),且 `onplay` 每次都回满——流反复「起播即断」时额度永远回满,可以无限循环。现在分两层:**连续断流额度**(`RECOVER_BUDGET=2`,`onplay` 回满)与**冷却窗口**(`RECOVER_WINDOW_MS=60s` 内最多 `RECOVER_MAX_IN_WINDOW=3` 次,独立计数)。**回满只回额度,不清冷却窗口**;冷却判据必须排在额度判据之前。
- 同一类坑(额度型机制):任何「失败次数上限 + 成功后回满」的设计都要问一句——回满会不会把时间维度的保护也一起清掉?答案是会,所以保护必须分层。
- 轨道错误:音轨原来没有 error 处理(只有 video 有),音轨 token 过期时画面继续、声音消失且不恢复。现在 video/audio 走同一入口 `handleStreamError`;但**换源/关闭时浏览器同样会抛 error**,所以要按源路径过滤(`isManagedStream`),否则换一次档就白耗一次恢复额度。
- 拖动进度条:`timeupdate` 约 4Hz 无条件回写滑块 → 拖动时与用户抢。守卫要用 `pointerdown`/`input` 置位、`pointerup`/`change` 清位;但**键盘改进度条没有 pointerup**,滑块会永远不回写——需要空闲兜底(1.5s 无输入即视为结束,8s 兜底强制解卡)。
- 适用:任何播放器/流媒体场景的断流恢复与进度条交互。

### b站下载:预期内的风控不是异常——轮次级短路 + WBI 自实现(2026-11-30 TECH-05)

- **规则**:`UpstreamRateLimitError`(412/429 冷却)是**预期内的状态**,不是「未知异常」。旧实现逐 UP `log.exception`,冷却期里一轮刷几十条 ERROR+堆栈,真异常被淹没;且冷却中仍逐 UP 等满 5 秒间隔去撞本地 governor 的快速失败。现在 `refresh_once` 捕获一次就短路剩余 UP 与合集,只打一条 WARNING(带剩余秒数),状态记 `last_rate_limited`/`cooldown_until` 供 UI 提示;游标一概不动(与 INV-AR-05 同口径)。
- **WBI 签名自实现**:旧实现构造 yt-dlp 的 `BiliBiliIE` 并用私有 `_sign_wbi`——key 每 30 秒过期后由 yt-dlp 内部自发 nav,**不经 governor**(绕开 INV-BAPI-01)。现在 `bilibili_api._WbiSigner` 自己取 key(nav 走 `governed_get`,30 分钟缓存)、按 mixin 置换表合成、参数过滤 `!'()*` + 排序 + urlencode + md5;上游报 key 失配(code -403 且 message 含 wbi/校验/verify,或 message 为空)时强刷一次重签。**算法对拍测试**在 test_app.py(`test_wbi_signer_matches_yt_dlp_algorithm`),改签名逻辑先跑它。
- **抗风控参数**:`arc/search` 带 `dm_img_list/dm_img_str/dm_cover_img_str/dm_img_inter`(与 yt-dlp 同取值规则)与按认证上下文缓存的 `buvid3`(只驻内存,`reset_data_caches` 清空)。**效果需两周日志观测**(基线:12 天 3 次 412 全部来自本接口),别在一次运行后就下结论。
- **可中断调度**:`start_loop` 用 `threading.Event.wait(interval)` 取代 `time.sleep`;`config.set_config` 改 `auto_refresh_minutes` 后调 `notify_config_changed()` 立即唤醒。测试桩随之从 `time.sleep` 换成 `_wakeup_event.wait`(见 test_auto_refresh 的 `_run_poll_loop`)——再改回去时记得同步。
- **适用**:任何「上游限流/冷却」类状态;任何依赖第三方私有 API 的签名/加密实现(对拍测试是唯一可靠防漂移手段)。

### b站下载:在线播放回源白名单漏 B 站新 PCDN 域族→整次解析 500(2026-11-28 实测定案)

- 规则:在线播放有**两道主机白名单,必须分开**——输入闸门(`input_url_allowed`,只接受 B 站视频页地址,用户能喂进来的)与回源闸门(`stream_url_allowed`,只接受 B 站自家 CDN 主机族,上游能下发的直链)。过去两者共用一份清单:回源清单会随 B 站换 CDN 供应商增补,共用就等于每补一个 CDN 域就开放一个可被 yt-dlp generic 提取器解析的站点——SSRF 面跟着白名单一起变大。
- 事故:B 站新增 PCDN 节点域 `mountaintoys.cn`(`xy<ip>xy.edge.mountaintoys.cn`),旧清单不含 → `_register` 抛 ValueError → 直连路径的 `except Exception` 把它吞掉、白跑一次 2.5s 的 yt-dlp 回落 → yt-dlp 路径撞同一堵墙 → 整次解析 500,该视频 100% 播不了(2026-11-25/26 应用日志实测 4 次 500)。白名单命中与否和视频能不能播是同一件事,不是「安全 vs 可用」的取舍问题。
- 修法:①回源清单补 `mountaintoys.cn`;②单条轨被拒时只跳过这一条(`_register_track`),并在日志里记下被拒的主机名——B 站再换域时日志直接告诉你该补哪条,不用等用户报障;③全部视频轨被拒时抛 `StreamHostNotAllowedError` → 路由回 502 `stream_host_not_allowed`,不返回 500、不白跑 yt-dlp 回落。
- Why(泛化):白名单类机制要同时具备三件事——**命中要全**(漏一个域族=一批功能死掉)、**落空要软**(一条不中不该带走其余)、**失效要可见**(被拒的主机名进日志,能主动发现而不是等报障)。只做「fail-loud」的那一半,换供应商那天就会全线崩。
- 适用:任何「上游域名会变的白名单」场景(CDN、图床、回调源)。

### b站下载:直连 API 路径与 yt-dlp 回落路径共享同一道墙时,别让回落白跑(2026-11-28 同一批次)

- 规则:直连 API 路径与 yt-dlp 回落路径拿到的是同一批上游直链,也就共享同一道回源白名单。直连路径因白名单失败时,回落并不会绕过这堵墙——只会多烧一次 2.5s 的 CPU 提取,然后在 yt-dlp 路径上原样再炸一次。
- 修法:直连路径若**一条视频轨都没注册成功**且失败原因是主机族被拒,直接抛 `StreamHostNotAllowedError`,不再回落 yt-dlp(回落只保留给「上游结构不同/风控/番剧」这类真需要换提取器的场景);路由把它翻成 502 + 稳定错误码。
- 泛化:「快速路径 + 慢路径回落」这种双轨设计里,要先分清**两种失败**——「这条路走不通,换条路可能行」(该回落)与「这条路走不通,换条路也一样」(回落=白跑)。判据是两条路是否共享同一个失败条件。

### b站下载:播放「莫名卡顿」定案=CDN节点间歇停顿+前端硬seek放大,已落软纠偏+埋点(2026-11-24)

- 规则:B 站 playurl v3 下发的 CDN/PCDN 节点(upos-sz-estgoss、mcdn.bilivideo.cn 家用节点族)存在 0.6-2s 的**流中停顿**,长读探针(连续读 16MB 记逐 64KB 间隔)6/6 轮复现于 17:35-37 窗口,17:40 同主机转净、停顿漂到 mirrorcoso1——停顿随时间/节点漂移,是节点自身负载抖动,非本地中继(同窗内 estgoss 两轮全净即为主机特异性证据)。瞬时吞吐探测(单次 curl 计速)抓不到这种抖动,均速 600KB/s+ 看着健康照样卡;日志零 403/零异常≠链路干净。
- 排除项都有实测:mihomo 实时连接表(connections API,unix-socket)确认 api.bilibili.com/bilivideo.com/mcdn 全 DIRECT(11-23 的 403 是当时全局模式,规则文件 10-27 起就有 DIRECT);当天无下载任务;取流路由(Range 透传/断连关流/连接池)与 werkzeug threaded 无问题。
- 卡顿机制:停顿撞上浏览器缓冲低位→视频 underrun→音画偏差超阈值→前端硬 seek 音轨→「画面停+声音跳」双重观感。前端放大器已改(player.js syncAudioToVideo):0.25s 内不动、0.25-0.6s 用 1±0.15 倍速微调追平(基准读 SPEED_KEY,不覆盖用户档位)、>0.6s 才硬 seek。
- 新增埋点闭环:player.js 把 video/audio 的 waiting/stalled(2s 节流)与 resume(绕节流,带 stallMs)POST /api/client-log(app.py 新路由,bd.client logger,≤8 条/次越界 400),落 app.log 后可与取流访问日志按时刻对上——下次报障直接看「播放诊断 kind=waiting ... ahead=...s」。
- 契约测试:test_player_audio_drift_soft_correction / test_player_buffering_diagnostics_reported / test_client_log_endpoint_validation(test_app.py 末尾区);全量 521 passed。遗留项:后端读缓存(每 token 常驻预读连接+环形缓存,浏览器 Range 全部命中缓存)是治本方向,若软纠偏后观感仍卡再评估;埋点数据显示 ahead 低企+waiting 密集即坐实缓冲击穿,可反向指导要不要降档。

### b站下载:画面缓冲停住时声音必须跟着停——联动只能单向、只碰音轨(2026-12-08)

- **现象**:在线播放「有时卡、音视频不同步、音视频重复播放」。
- **取证**(`data/app.log` 的「播放诊断」):视频轨 waiting 时 ahead=0–3s,同一时刻音轨 ahead=100–250s,且音轨位置成段超前再被拉回(视频停在 365.2s、音轨走到 370.7s;另一会话音轨 152.1s → 146.1s)。机制:视频轨缓冲耗尽时 `<video>` 自己停(readyState<3,但 paused 仍为 false、不发 pause),`<audio>` 没有任何理由停 → 声音继续往前 → 画面恢复后偏差超阈值 → `syncAudioToVideo` 硬 seek 音轨 → 那一段声音重播一次。
- **修法**(player.js):播放中途画面 waiting(画面不可播、音轨可播)→ `holdForVideoStall()` 暂停音轨并置 `trackHold`;画面 playing 且可播 → `resumeAfterVideoStall()` 对齐音轨位置后直接 `play()`;`trackHold` 期间 `syncAudioToVideo` 不做纠偏;停顿期间按播放键 = 暂停两条轨(画面此刻 paused 仍是 false,只改图标的话缓冲一恢复就自己续播)。
- **三条实测教训**(都是真实浏览器回归抓到的,桩测不出来):
  - **反向联动会死循环**:「音轨 waiting 就暂停画面」看着对称,实际会和起播逻辑互相触发——画面恢复 → 音轨被对齐时短暂 waiting → 画面被暂停 → 音轨恢复 → 画面被拉起 → 再对齐……22 秒内循环约 4.6 万次。音轨缓冲一直比画面多出一两百秒,缺数据的只有画面轨;联动只能单向、只调用音轨的 play()/pause()。
  - **起播 / 跳转后的等待不联动**:起播瞬间两条轨会接连 waiting(那时都还没真正走起来),当成中途停顿会让两轨互相暂停、谁也起不来。判据:进入 waiting 的轨不可播、另一条轨可播才算中途停顿。
  - **恢复时不要等音轨的 readyState / canplay**:音轨刚被暂停过 readyState 是 1,暂停中的 `<audio>` 不再发 canplay,「等就绪再续」等于永远没声音(实测画面走到 127s、音轨停在原位)。直接 `play()`,数据不够时浏览器让它自己等。
- **卡顿本身**:日志里的卡顿会话集中在特定时段,是 CDN 节点当时吞吐跟不上码率(同一片源换个时段经本机取流代理实测约 9 MB/s、4K 缓冲余量 60–110s、不卡)。所以默认仍起最高档,另加**缓冲连击自动降档**(`noteVideoStall`):缓冲余量 ≤1.5s 的停顿 45 秒内 ≥2 次降一档,每次播放最多 2 档,跳转后 3 秒内的等待不计,用户亲手选过档位则不降;降档不重设音轨 src(同一个地址重设也会让 `<audio>` 重新加载)。
- **测试**:`tests/js_runner/player_robustness_test.mjs` 新增 6 个场景(画面停顿联动、起播不互锁、停顿边界、音轨事件不碰画面、自动降档等),8 条反向变异逐条验证能抓到回退。桩的 `play()`/`pause()` 必须照实记 `paused`(见 `makeElement`),否则「暂停了没有」无从断言。
- **自动化浏览器回归的坑**:由自动化触发的点击,浏览器会把随后带声音的自动播放暂停掉(不是播放器逻辑);页面长时间运行还会失效。真实浏览器回归要区分「自动化环境的自动播放限制」与「播放器缺陷」——判据是看 `pause` 事件时画面的缓冲余量与 readyState,以及暂停调用来自哪一行。

### b站下载:在线播放解析已切直连 API 快速路径(2026-11-20)

- 未签名 x/player/playurl 带应用登录 Cookie 完整生效(qn=127&fnval=4048&fourk=1,实测 1080P 档位齐全,与 yt-dlp 路径一致);view(0.26s)+playurl(0.28s)≈0.55s,稳态含开销 0.76s;yt-dlp 路径 2.4-2.6s。多 P 用 view.pages[p-1].cid 取 cid 与时长;失败(番剧/-404/风控/未登录)一律回落 yt-dlp;resolve 按 URL 缓存 10min、只缓存成功结果。
- 杜比/FLAC 在 dash.dolby/dash.flac,故意不取(<audio> 解码不稳,标准 AAC 是口径);档位标签复用 quality._format_label({"quality":id},height)+同高度留码率最高,与 classify_formats 归一化一致。
- bilibili_api 新增 fetch_video_view/fetch_playurl(失败静默 None,意外异常才 warning);online.py CDN 转发用 _CDN_SESSION 连接池 + getter 兼容模式(requests.get is not _requests_get 让路测试桩,与 bilibili_api._get 同款)。
- 契约测试只整体 stub online.resolve/open_upstream,内部重构安全。.venv 才是项目解释器(服务器 ps 显示 Cellar framework 路径是 venv symlink 的解析结果);服务器运行时 import app 会撞 instance_lock(锁检查在启动期),冒烟靠 pytest 全量。
- README v2.7.0 曾漏底部链接引用(docs 存量失败),发 v2.8.0 时已补;test_auth 两个失败是工作区另一批未提交改动的存量问题。
- 用户再提 iframe 嫁接:维持 v2.5.3 结论(跨站 Cookie 拿不到登录态只给 360P/480P,tests/test_app.py:3520 契约测试锁死),用提速后的内置播放器替代,完整体验走播放器右上角「B 站」按钮,不嫁接。

### B站在线播放「解析200取流403」:CDN直链绑定签发出口IP,TUN抖动是根因(2026-11-23实测定案)

- 规则:playurl v3 直链带 oi=签发出口IP,CDN 校验取流 IP 一致性,不一致 403。TUN 切节点/分流让 api.bilibili.com 与 CDN 域族(akamaized/bilivideo.com·cn/mcdn PCDN,xy115x231x41x14xy 这类 xy 编码主机=IP 编码 PCDN 节点)出口错位或抖动时,表现为解析全 200、/online/stream 全 502、app.log 刷「在线播放上游返回 403」+偶发 SSL EOF;前端断流自恢复(重解析×2)救不了持续错位窗口。出口稳定即自愈;取流本身没坏,缺的是自愈——2026-11-23 晚已加固:open_upstream 撞 403 就 _resolve_uncached 绕过解析缓存重签,把同档位新直链换到同一 token 上重试一跳(3 秒冷却内同视频只重签一次,找不到同档不乱换,重试仍 403 即认输),解析缓存同步换新;真网实测签名改坏→403→自动重签→206。海外出口还会让部分视频(实测 Rickroll 官方 MV)报 geo-restricted,已改:online.VideoUnavailableError→路由 404 video_unavailable(含 BV 不存在的 KeyError(bvid)),前端照服务端原因提示且不重发。实测定案补充:故障窗口出口是海外 IP,23:16 变成国内联通直连——换出口=根因的第二证据,再遇「点谁都播不了+部分视频地区限制」先看 TUN 是否把 B 站流量切到了海外出口。
- 诊断套路:①app.log 先分 403(被拒)与 SSL EOF(链路断);②直链 oi= 整数解码成点分 IPv4,对比 api.bilibili.com/x/web-interface/zone 的出口;③standalone 探针(.venv python 直接 import bilibili_auth/BROWSER_HEADERS 复刻解析链)实测 CDN,区分「码坏了」vs「网分家了」。open_upstream 失败日志已带 CDN host 且请求行脱敏。重启 app.py 会把活跃任务改标 interrupted(终态不续传)——重启前先查 tasks.json 无非终态任务;直接 nohup python app.py 拉起即可(别走启动器,它会 open 浏览器)。
- 适用:本项目任何「解析成功播不了」类报障;普适于「API 正常但媒体/下载 403」的代理链路。

### b站下载:token滑动续期修「播一半自动暂停」+长沙发分段+Esc统一(2026-11-17 第三轮)

- 自动暂停根因:online.py 播放 token 30 分钟 TTL 硬过期不续期;播放中浏览器取下一段 Range → lookup 判过期 → 404 token_expired → <video> 静默停住(在线模式原来没有任何 error 处理,310 行的 error 提示只挂本地模式)。修复两件套:①lookup() 滑动续期(每次取用续 30 分钟,created+105 分钟绝对上限,防续过 CDN 直链自带约 2h 的 e= 有效期);②player.js 加 v.onerror 在线模式断流自恢复 recoverOnlineStream(重新解析 /api/online/qualities → fillQualities → playOnlineAt(keepTime:true) 断点续播;额度 2 次,onplay 回满,onlineUrl/onlineMeta 模块级保存;用尽提示手动重开)。
- 长沙发分段(用户原话「做成一个长沙发点击切换的那种」):uc-auto-row/uc-auto-pill(UP/追更/收藏档位)与 pl-segs/pl-seg(播放器倍速/清晰度)统一——容器 border-radius:999px+overflow-x:auto 裁圆头、gap:0、分段无边框同底色相邻连成整条(浅底 var(--bg-soft)/封面暗底 rgba 白);「不自动下载」选中态白卡面改反色 var(--text-main) 底+var(--bg-card) 字(浅色=黑底白字),原 var(--text-mute)+bg-soft 灰底几乎看不见被打回。纯 CSS 改造,JS 模板与 onclick 全部不动。
- 关键坑:main.css 受契约测试锁定(test_app.py):.uc-auto-pill.on{color:#fff;background:var(--accent-bright 前缀、三上下文 marker 规则内必须保留首个 color:var() 与 background:var()(对比度测试用正则提取 var 名算 WCAG,改成 transparent 会 IndexError)、.pl-seg.on{、.up-list/.fav-folder/.fc-head 的行规则前缀。改 UI CSS 前先 grep tests 里的断言字符串。
- 运维:改 online.py/app.py 需重启;lsof -ti:5050 拿 PID 后 kill,用启动脚本同款 .venv/bin/python app.py(run_in_background)重启;系统 python3 没装 requests,验证脚本必须走 .venv/bin/python。
- 验证:全量 pytest 179 passed;浏览器实测 Esc(history 输入→Esc→val 空且 meta 复位)、长沙发四语境(封面网格/fc-head/fav-folder/up-list 全部单行 rowH22 不换行不溢出)、倍速 2×↔1× 与清晰度切换正常;滑动 TTL 离线单测通过(lookup 续期、上限、过期拒绝)。

### b站下载:ES module 导入带 ?v= = 双实例,已全量移除(2026-11-17 修复)

- 根因类:同一模块被不同 specifier 导入(?v=x vs 裸路径)= 两个 URL = 两个模块实例 = document 级监听器注册两遍。症状按模块而异:player.js toggle 先 pause 又 play 互相抵消(播放/暂停必坏);follow.js 关注点击会双 POST;search.js 回车双搜索但被 inflight.abort() 掩盖(第二次 abort 第一次,所以长期没暴露)。
- 修复:static/js 下 11 处导入的 ?v= 全部剥掉(app.js 9 处/newdl.js 1 处/pages/fav.js 1 处),跨文件配对(downloads 被 app.js+newdl.js 导、seasons 被 app.js+fav.js 导)同步变裸,static/js 已零 ?v=。index.html 入口 app.js?v= 与 main.css?v= 保留:单次加载不冲突,且 test_app.py:3297 锁定这两个串。
- 规则:ES module 的 import 路径永不带 ?v=;静态文件 no-cache+ETag 本就不需要版本号,以后改 JS 只改文件、不 bump 版本号、新导入一律裸路径。
- 验证法:浏览器 run_script 给 HTMLMediaElement.prototype.play/pause 打补丁记录调用栈后真实点击,一次点击应只产生一对调用(video+audio 双元素同翻是本应用的音画同步设计,不是双触发)。

### yt-dlp cookiesfrombrowser 只读一个 profile(2026-11-22 实测)

- **规则**:yt-dlp 的 `cookiesfrombrowser=('edge',)`(不带 profile)在 profile=None 时,会在浏览器用户目录里递归找 **mtime 最新**的那个 Cookies 库——只读一个 profile。同一台 Edge/Chrome 通常有多个 profile(Default + Profile N),站点登录态一般只在其中一个 → 读错 profile 时上游接口照样 200,但没有登录态,表现为「浏览器里明明登录了,程序却显示未登录」。
- **证据**:b站下载项目实测:Default(娱乐)=449 cookie / 20 个 bilibili / **无 SESSDATA**;Profile 2(工作)=2329 / 40 / **有 SESSDATA**。yt-dlp 源码 `cookies.py` 的 `_extract_chrome_cookies`:profile=None → `_find_files(search_root,'Cookies')` → `_newest()` 取 mtime 最大那个。
- **修法**:自己枚举 profile(读 `<browser_dir>/Local State` 的 `profile.info_cache` + 目录兜底),逐个用 `cookiesfrombrowser=(browser, profile)` 显式提取,取第一个真带目标站点 SESSDATA 的;**不要重写解密**(yt-dlp 对 macOS 钥匙串、Chromium v10/v20 的处理最完整)。解析与下载必须用同一个 profile,否则「界面已登录、下载却带另一个 profile 的 Cookie」。
- **适用**:任何用 yt-dlp 读浏览器 Cookie 的项目。另:Windows 上 Edge 自 127 起对 Cookie 做了 App-Bound 加密,yt-dlp 多数情况解不开,浏览器免登录在 Windows 不可靠。

### b站下载:在线续播的服务端进度只给位置、没有时间戳(2026-12-01 PROD-05)

- **字段口径**:`/x/player/playurl` 的 `last_play_time` 是**毫秒**(探针实测 18000 ⇔ 观看历史 `progress=18` 秒),`last_play_cid` 指向进度所属分 P;它随现有解析请求一起返回,**不新增上游调用**。`/x/player/wbi/v2` 也带同名字段但要 WBI 签名,不采用;`/x/v2/history/cursor` 实测空响应。
- **比较口径**:服务端进度**没有时间戳**,不能拿「这次请求的时刻」当 `updated_at`——那会把几分钟前网页端留下的位置刷成「刚刚」,压过应用内刚看的位置(应用不回写 B 站,服务端位置一直不变)。按值去重:同一位置值首次被观测到的时刻才是它的 `updated_at`,值变了才算上游更新。
- **多 P**:按 `bvid:pN` 分键;`last_play_cid` 与当前 cid 不匹配就不续播(不能把上一集进度套到这一集)。
- **不变量**:`resume` 恒存在、失败静默降级;`<1%` / `>95%` 从头;前端 `onlineUserSeeked` 之后不再抢;保存走 `POST /api/online/progress`(只写本机,不发心跳)。进度是派生数据,写坏按空处理、不 fsync。

### b站下载:画中画必须双通道判定,不能只看 pictureInPictureEnabled(2026-12-01 PROD-07)

- **坑**:macOS 的 WKWebView(pywebview 6.2.1 默认配置)里 `document.pictureInPictureEnabled` **是 true**,但 `video.webkitSupportsPresentationMode('picture-in-picture')` **返回 false**——壳的 WKPreferences 默认关掉了 PiP。只认标准开关会做出一个「点了没反应」的假按钮。
- 口径:两条通道都探测(标准 `requestPictureInPicture`、WebKit `webkitSetPresentationMode`),都不可用就**不生成按钮**(不是置灰);WebKit 的判定要等 `loadedmetadata` 之后(媒体未就绪时它一律答 false)。
- 生命周期:关闭 / 换台 / 连播切下一张 / 进全屏前都先 `exitPip()`;全屏与画中画互斥,进一个先退另一个。状态只认实际事件(`enterpictureinpicture` / `leavepictureinpicture` / `webkitpresentationmodechanged`),不做乐观猜测;`NotSupportedError` 时收起按钮。
- 适用:任何在系统 WebView 里跑媒体的桌面壳。

## S2 前端定稿（卡片、封面覆盖件、分段选择器、顶栏）

### b站下载:三个无障碍/CSS 通则(2026-11-30 TECH-11)

- **「`display:flex` 盖掉 `hidden`」是通则**:任何 `display:flex` 的行都要显式写 `[hidden]{display:none}`。已修三处(`.pl-*`、`.search-clear`、`.app-exit-row`)——源码形态下账号抽屉里的「退出应用」行原本照常可见,点了只得到 `not_packaged`。
- **`visibility` 是离散属性**,与 `transform`/`opacity` 一起做 ease 过渡会在 50% 处翻转,元素滑到一半凭空消失。过渡拆两份:隐藏方向 `visibility 0s linear <时长>`、显示方向 `visibility 0s`。
- **「背景 inert」与「浮层自身 inert」是两件事**:只给背景加 inert,关闭态抽屉内的二十来个控件照样能被 Tab 到(且可聚焦元素落在 `aria-hidden` 容器内是 ARIA 违规)。抽屉要自己管 inert,且模块加载时就要给首屏置上(`readyState === 'loading'` 时推迟到 `DOMContentLoaded`)。顺序:开抽屉时**先**移除 inert **再** focus(焦点落在 inert 子树里会被退回 body,焦点圈定就断了);关抽屉时先解除背景 inert,再置抽屉 inert,最后归还焦点。
- **live region 只播报状态**:任务卡原来整块 `.dp-meta` 带 `aria-live="polite"`,而进度/速度/ETA 每秒就地改写,读屏持续刷屏。现在 live region 收窄到 `.dp-status-live`(只含状态标签),数值在其外;两种视图(列表/网格)都要有,否则行为不一致。

### 合集/收藏自动下载分段与网格卡胶囊布局(2026-11-17)

规则:追更合集/我的收藏的下载配置已从下拉迁为与 UP 卡相同的平铺分段——seasons.js collectionAutoPick(app.js 桥同名,已弃 collectionAutoChanged/_qualityOptionsHtml;点当前态不重复请求,__off→/api/collection/remove、未订阅→add(title 从卡片 data-title 带入)、已订阅→set-quality,后端 already:true 兜底);「已订阅在前」排序走 _orderDirty 缓存,只在列表加载/订阅状态迟到回调时重算,点分段/订阅永不重排(位置不跳原则扩展到这两页)。网格卡「标题+分段」同排放不下:7 颗胶囊 max-content≈357px vs 卡内容宽≈366px,flex-basis:0 的标题只分剩余被挤到 1.2px——正文 flex-wrap:wrap + 分段行 flex:0 0 100%(标题一行、分段整行在下),行式视图 nowrap+overflow-x:auto 横滚。
Why: 多胶囊同排时 max-content 与标题剩余空间同量级,会静默把标题挤没,浏览器实测才发现。
Apply when: 往卡片标题行/正文同排塞分段、徽标等多控件前,先按 max-content 估算容量,放不下就换行成「标题一行+控件整行」。

### 模板字符串少一个收尾引号=属性被吞:子串契约测不出,要行为级解析断言(2026-11-17 合集分段 bug 复盘)

规则:给卡片/控件写 JS 模板串时,跨模板段拼接的属性(段1结尾是属性值中间、引号在下一段开头)必须在**每个反引号段结尾**核对引号闭合;契约测试不能只查子串(「data-value 在源码里」≠「属性活到 DOM」),对内联 HTML 模板要新增行为级断言——把模板段按真实插值拼成字符串走 html.parser 解析,断言关键属性独立存活(class 只含样式类、无幽灵属性)。upAutoControlHtml(有引号,工作正常)与 collectionAutoControl(缺引号)逐字对照是定位关键。
Why: 2026-11-17 生产 bug:seasons.js collectionAutoControl 按钮模板 class="uc-auto-pill${...}${...} 段尾少一个 ",浏览器把 data-value="__off" 吞进 class——DOM 7 颗胶囊文本/高亮/onclick 全对(旧子串测试全绿、浏览器 DOM 检查也全对),但 dataset.value 永远空串:点「不自动下载」被守卫当成点当前档静默 return,0 请求;点具体档静默按「最高」提交;未订阅点 off 反而误订阅。取证链:服务器日志 0 条 remove + 用户 15:50 拉过 200(排除旧缓存)+ 磁盘=下发(mtime 对照)+ 浏览器 elementFromPoint/getAttribute 诊断出 data-value=null。
Apply when: 写/改任何拼段式 HTML 模板串后,逐段核对引号闭合;给它交付涉及内联模板的前端改动时,契约测试补一条「插值+解析」行为断言,别只用 grep 子串。

### b站下载:合集/收藏卡升级为视频卡式+切档就地同步+22014幂等修复(2026-11-17 第四轮)

- 卡片结构:合集/收藏网格卡与 UP 卡统一——档位沙发压封面左下角(复用 .uc-actions 暗渐变条,容器 padding-right:96px 给「n 个视频」角标避让),标题下加 .fc-meta 元信息行(UP 名 · 更新时间/最近收藏 · .vi-follow 关注胶囊);行式视图把 UP 名/时间并进 .fav-count 行。卡片 onclick 守卫用 `closest(.uc-auto-row,.fc-meta,.vi-follow)||goPage(...)` 短路表达式——裸 `if(...)` 会被「内联处理器必须挂桥」契约测试打回。
- 数据源:fetch_collected_seasons 已补 upper.name/mid(列表接口自带,零额外请求;注意 upper 必须在列表推导内取,曾写在外面 NameError);收藏夹列表接口没有 fav_time,「最近收藏 x天前」从 /api/fav-content 条目的 fav_at 学习进 localStorage(bd_fav_latest),学到才显示不硬编。UP 卡「共 n 个视频」没有现成免费字段:订阅 UP 可从后台检查的 arc/search data.page.count 顺带回写,非订阅 UP 要额外 sensitive 请求(未实施,已给用户方案)。
- 切档卡顿根因不是后端建任务(切档不发下载请求),是前端收尾 renderPage()/renderUps() 整页重渲染重建全部卡片(封面/头像重挂)闪一下;修复=syncRowSegs(btn 的 .uc-auto-row)就地同步 aria-pressed/class,不重渲染。订阅/退订仍走接口,换档纯本地+set-quality。
- 新增带 .vi-follow 的卡片后必须在对应渲染器末尾调 refreshFollowChips()(renderOverview/renderFolders 原来不调,胶囊永远停模板态「关注」——实测远古野已关注却显示关注才暴露)。follow.js toggleFollow 用 dataset.followed 判方向,依赖 refreshFollowChips 落态。
- 真 bug:B 站「重复关注」实际返回 code=22014(message=已经关注用户无法重复关注),modify_relation 只豁免 22013 → 对已关注 UP 点关注必 500;已改 22013/22014 都按成功(幂等)。
- 运维坑:bash run_in_background 有 1 小时硬上限(bg 任务超时被杀),不能用来托管用户的长驻服务器;重启一律 kill(lsof -ti:5050)后 `open 启动.command`(Terminal 独立进程)。追更检查机制备忘:守护线程每 AUTO_REFRESH_MINUTES(下限10min)一轮+手动 /api/up-list/check,非阻塞锁忙则丢弃;UP 串行间隔 5s 防风控;UP 用时间游标(last_seen ts+bvid+同秒集),合集/收藏用 bvid 基线集合;入队前 downloader.is_downloaded 过滤,失败靠任务史指数退避(≤8 次)。

### b站下载:换档「卡一下」真凶=守卫误吞换档点击(2026-11-18 第五轮)

- 真凶不是网络也不是重渲染:`if (turnOff === !existing) return;` 这条「点当前状态不重复」守卫在**订阅状态下恒为真**(turnOff=false 且 !existing=false),把换档点击整个吞掉——零请求零高亮,看起来像卡死。之前测试「换档正常」的场景全在播放器(另一套代码),卡片档位换档从 Day 1 就被吞。UP 卡同样写法同样中招。修法:守卫只拦真正的重复——`if (!existing && turnOff) return; if (existing && normAutoQuality(existing.quality) === value) return;`。教训:**恒等式守卫要代入两态验一遍**,别只验当初写它的那个场景。
- 顺手落了乐观切换(先亮后请求,失败回滚,`row.dataset.busy` 防叠加):换档 3ms,真正慢的是订阅分支(add 要打 B 站拉基线,0.5-1.6s);app.py /api/up-list/add 加快速路径——清单里已有且游标齐全直接返回,重订阅 1.6s→75ms。游标缺失必须仍走 register_up(否则 fetch_new 游标为空会把历史投稿全部当新增入队)。
- 追更页「追更中」角标已撤(用户:本页全部是追更中,零信息量;网格 uc-badge+行式 fav-tag 都撤),收藏页的条件角标保留+切档收尾用 bd-coll-sub 自定义事件就地补/摘。契约测试断言已翻转。
- 合集卡 UP 名与视频卡 .vi-ident a 同构:space 链接 target=_blank,样式对齐(12px text-soft,hover 品牌粉),不加粗。
- 浏览器实测协议补充:MutationObserver 测高亮延迟时 observer 要在 evaluate 里装、点击用 page.mouse 真实点击;若页面 reload 后还在首页,先点导航再测。data-value='2160P' 等档位值是内部值,与胶囊文案(4K/2K/1080/720)不同,定位分段要用文案匹配。

### b站下载:沙发两端自圆+收藏角标撤下+toview发布时间(2026-11-18 第六轮)

- 长沙发左圆右方的根因:分段本体 radius 0、圆头靠容器 border-radius+overflow 裁出,但容器(flex:1 拉伸)比分段链宽时右端裁不到——UP 卡 uc-actions 宽 617px、分段链只到 317px。修法:`.uc-auto-row .uc-auto-pill:first-child{border-radius:999px 0 0 999px}` + `:last-child{...999px 0}`,播放器 .pl-seg 同款;容器裁切保留作滚动兜底。测试断言已加。
- 收藏页「追更中」角标(网格 uc-badge+行式 fav-tag)也撤了:档位沙发本身就是订阅状态,角标重复;上轮的 patchFavBadge/bd-coll-sub 广播机制随角标一起删(唯一消费者)。追更页上轮已撤。共享模板的 ${badge} 插槽保留(测试断言)。.fav-tag 样式规则保留但已无使用方。
- fetch_watchlater 的 _video_item 原映射 view_at_key='tview_at'——toview 接口条目根本没有该字段(是 add_at),发布时间一直为空;改 'pubdate'(条目自带)与首页卡片口径一致。改 bilibili_api.py 需重启。
- 浏览器验证注意:run_script 30s 硬上限(外层 timeout_ms 无效),location 跳转+reload+多页遍历的超长脚本会 SCRIPT_TIMEOUT,拆小段;每段开头先用 evaluate 确认当前 active 页再动作。

### b站下载:收藏夹拼图封面+合集/收藏发布时间(2026-11-18 第七轮)

- 收藏夹列表接口(created/list-all)的 cover 常为空,卡片一直「暂无封面」。新链路:/api/fav-folder-covers(app.py,内存 TTL 600s)→ fetch_fav_folder_covers(bilibili_api.py,一夹一请求 x/v3/fav/resource/list?order=mtime&ps=18,取前 9 张 https 封面,单夹失败不影响其他夹)→ lib.js collectionCoverMedia 按实际张数选版式:>=9→3x3、4-8→2x2、1-3→单图,皆无才落「暂无封面」;collectionCard 新增 covers 参数向后兼容(追更合集卡不受影响)。fav.js 数据到货后 patch-in-place:媒体插到 .fc-placeholder 之后才能盖住占位(占位符是首个子节点),不整页重渲染;重渲染路径 folderCard 直接带 covers Map。
- 发布时间:x/v3/fav/resource/list 与 x/space/fav/season/list 条目自带 pubtime,两处 view_at_key="pubtime" 零额外请求补齐;fav_time 是收藏时间别混淆。B 站各接口时间字段名不一(watchlater=pubdate/首页=pubdate/这两处=pubtime),先探测原始条目 key 再映射。
- 浏览器 run_script 协议补充:script worker 里没有 document/setTimeout,DOM 读写与等待一律放进 page.evaluate(evaluate 上下文里能用 setTimeout);mcp_browser 在 run_code 内用 tools.mcp_browser 调用。run_script 的 code 是字符串、访问不到外层闭包变量(自由变量直接 ReferenceError),动态参数要用 JSON.stringify 内联进代码字面量或作为 JSON 值传给 page.evaluate 第二参(2026-11-19 实测)。

### b站下载:账号头像+播放默认最高档+Finder按钮挪位(2026-11-18 第八轮)

- 头像:get_login_status(bilibili_auth.py)本来就调 NAV_API,加 "face" 字段(http→https)零额外请求;index.html .acct-avatar 内加 <img id="acct-face" hidden> 压在占位 SVG 上,CSS absolute inset 0;login.js setAccountFace(登录落图/未登录清空/onerror 回落),bd_acct_last 扩展存 face 供下次直接渲染。
- 播放清晰度默认档:原 fillQualities 是「记住上次档,否则 1080P」;且 markQualitySegs 每次把自动选的档写进 bd_play_quality,导致默认 1080P 被自己记忆固化。改为 markQualitySegs(0)(qualities 按高度降序 0=最高)并整个去掉 QUALITY_KEY 记忆;断流自恢复 recoverOnlineStream 必须先存 prevIndex 再 fillQualities(它会重置 state),markQualitySegs(prevIndex) 保档续播。
- 下载记录 Finder 按钮:原与时长胶囊同排(thumb-row)挤得时间左移;挪到 thumb-actions 里 mainPlay 之前(column flex 顺序=上方),CSS .thumb-actions > .vi-reveal 做 34px 圆钮与 vi-play-main 同款(position:static 必须,基类 .vi-play 是 absolute),lv 行视图 28px;lib.js 列表/网格两分支与 downloads.js taskCardHtml 同步改。
- 播放器实测协议:点首页卡 .vi-play-main[data-play-url] 直接 openOnlinePlayer;档位 sofa 读 #pl-quality-segs .pl-seg 的 .on;run_script 里轮询等待(每 500ms evaluate 一次)比单次长 sleep 稳。

### b站下载:顶栏统一刷新/视图/昼夜三钮(2026-11-18 第九轮)

- 顶栏顺序:新建下载 → tb-refresh → tb-view → tb-theme → 设置齿轮 → 账号;_page_toolbar.html 宏简化为只留搜索框,8 处调用点已清;四钮统一 32×32。
- 刷新分发:lib.js refreshCurrentPage() 优先 registerPage 的 ctrl.refresh(订阅页 refresh: refreshSubs 保绕缓存,收藏/追更 retry 兼顾详情态),无控制器则 refreshLib();新页面记得注册 ctrl.refresh。
- 昼夜:theme.js toggleTheme 按当前明暗取反(auto 也落成明确值),syncThemeBtn 跟 body.dark 换 sun/moon 图标;同步写 bd_theme + config-theme select + /api/config;暗色变量块 main.css 原本就有。
- 契约测试:顶栏顺序断言 html.index(tb-refresh)<tb-view<tb-theme<title="设置"(title="设置" 全文唯一);订阅绕缓存断言从 onclick 改为源码断言 refresh: refreshSubs + refreshCurrentPage 分发。
- 浏览器协议:mcp_browser network query 会剥 URL query(验不了 force=1),改用 afterSequence 序列边界对照实验——点按钮后只看新增请求(实测新增 cache/followings+followings 两条即证明强制拉新);改模板已重启服务器。

### b站下载:顶栏 ≤1180px 导航收成纯图标,截图目检别误判(2026-11-18)

- 视口宽 ≤1180px 时 @media(max-width:1180px) 把 .nav-item span display:none,顶栏只剩图标、新建下载只剩 +;浏览器截图验证导航文字时先看 innerWidth,窄了用 page.evaluate 读 span.textContent,别把响应式收纳当成改动丢字。账号钮在 920px 以下同样收(旧媒体规则)。

### b站下载:任务卡的动作位=元信息行,「取消」与「重新下载」同档 28px(2026-11-28)

- 规则:下载记录卡上的**按任务状态出现的动作钮**放元信息行(`.dp-meta`),不用页面级 32px 档,跟「取消」钮同档 28px(`.dp-meta .ghost{height:28px;font-size:12px;padding:0 10px}`)。进行中只给「取消」;失败/中断/已取消给「重新下载」。动作钮不挪到封面动作柱(封面只留播放键 + 时长),也不做成整行独占。
- 动因:任务内部的自动重试只有 2 次退避机会(`downloader.max_retries`);耗尽之后、或应用重启把活跃任务改标 `interrupted` 之后,下载记录里只剩一条死记录——用户没有任何「再来一次」的路,只能把链接重新粘一遍。**终态失败必须自带出路**,这是任务模型层面的缺口,不是 UI 装饰问题。
- 重新下载的语义:沿用原 URL、原清晰度、原分 P 重建一条**新任务**(`POST /api/task/<task_id>/redownload` → `downloader.start_download`),旧记录保留(历史不丢),不覆盖旧任务的产物;进行中的任务不给入口(同 URL 同档位会被活跃去重挡掉,409 `duplicate_task`);重解析失败回 502 + 原因,不甩 500。
- 验证:任务卡合成数据 → headless Edge(CDP)实跑:按钮渲染在 `.dp-meta` 内、高度 28px、点击后确实 POST 到 `/api/task/<id>/redownload`、控制台无报错。
- 泛化:**「自动重试」不等于「有出路」**。任何带自动重试的流程都要回答:重试耗尽之后,用户手上还剩什么?如果答案是一句错误文案,那是缺口。

## S3 发版与打包

### b站下载:新增根目录模块必须同步打包白名单(2026-12-01 v2.15.0 实测)

- **坑**:`build_local.sh` 用一份**显式白名单**把运行时 .py 复制进暂存目录(PROD-13 新增了 `cleanup.py`,没加进去)。源码跑 `selftest` 一切正常(目录里当然有那个文件),但冻结产物 `import app` 时直接 `ModuleNotFoundError: cleanup`。
- **为什么难发现**:单测、源码冒烟、ruff 全绿;只有「打包 → 跑冻结产物」这一条路能暴露。而 v2.15.0 的 CI 在冒烟步骤**挂起 50 分钟**才被发现(冻结包启动失败后没有如期退出)。
- **两道防线**(都已落地):① `tests/test_packaging_whitelist.py` 断言「根目录每个 .py 都在白名单里」与「白名单条目都存在」;② `ci.yml` / `release.yml` 的冒烟步骤加 `timeout-minutes: 4`,卡住按失败处理。
- **排查手法**:本地 `ARCH=arm64 bash scripts/build_local.sh` → 挂载 dmg → 直接跑 `BiliDownloader.app/Contents/MacOS/BiliDownloader --selftest`,比等 CI 快两个数量级。
- **适用**:任何「白名单进包」的打包链路;新增模块时先看打包脚本,别只看 import 能不能过。

### b站下载:发版链路的四道闸与 Release 物料自动生成(2026-12-01 TECH-13)

- **发版前跑全量测试**:闸门放在 **bump 之前**——此时仓库还是上一版状态,红的用例说明改动本身有问题,不是版本号落地导致的漂移。切完版本另有一次 `tests/test_docs.py` 复核(针对后者)。**两道闸分工不同,别合并。**
- **未发布段必须能重建**:切版本后不重建未发布段,下一次发版会在「找不到未发布段」处退出——而那正是准备发版时,离真发版只差一步。故把「切版本 + 重建未发布段」做成一个原子操作。另加两道显式失败:未发布段不在顶部(会让版本段乱序,直接破 `test_docs.py`)、未发布段只有占位(等于没写)。
- **推送要原子**:分两步推,第二步失败时提交已在远端 main、tag 还在本地,重跑会被「版本号与当前版本相同」拦住,人只能自己去 remote 收拾残局。`git push --atomic` 让「要么都成要么都不成」;失败要打印恢复步骤(服务端不支持 `--atomic` 时怎么分两步推、本地 VERSION 已变怎么复位)。
- **Release 物料自动生成**:正文取 CHANGELOG 对应版本段,标题取该段第一个加粗短语;逻辑抽在 `scripts/release_notes.py`(纯函数,CI 与本地测试共用同一份)。`generate_release_notes: true` 时 action 会把 GitHub 自动 notes 拼在我们的 body **之后**(源码 `prepareReleaseMutation`: `releaseParams.body = ${body}\n\n${releaseNotes.data.body}`),最终顺序是「人工正文在前、机器清单在后」。
- **iss 版本同步不许静默**:匹配不到(或匹配到多行)就明确失败。静默正则意味着发出去的包可能带着旧版本号,而没人会发现。
- 适用:任何「发布物料靠人工补」的流程——清单会被跳过,闸门不会。

### b站下载:产物扫描看不见自家源码——扫描关键词的项目目录名也不能从 cwd 推导(2026-11-30 TECH-04)

- **结构性盲区**:PyInstaller 对 PYZ 条目先匿名化 `co_filename` 再逐条 zlib 压缩,所以源码里的字符串常量与硬编码路径在产物里**完全不可见**(实测产物主程序里自家字符串 0 命中)。原先只扫产物,等于「源码里的家目录路径」这一类泄露无人拦截。修法:在**编译之前**对暂存源码树里会进包的那部分(根 `*.py` + `templates/` + `static/`)扫一遍文本层。
- **关键词的项目目录名必须显式传**(`--project-dir`):打包时 cwd 是随机名的暂存目录,`Path.cwd().name` 拿到的是随机串——「仓库名硬编码在源码里」这类泄露拦不住。构建脚本两处扫描调用都显式传仓库根。
- **豁免要按精确特征**:原先「`.dll` / `.bin` 一律不读内容」会漏掉自家产出的二进制;改成读所有非文本文件,只豁免上游特征(精确后缀 `.so`/`.dylib`/`.pyd`、上游目录、上游运行时文件名)。**路径片段匹配会误伤自家文件名**(如 `tabs.something.js` 被 `something` 之类的片段命中)。
- **canary 自检**:CI 上 `data/` 不存在(不入库),动态关键词为空,扫描器可能空转。构建时临时造一个含家目录样式路径的文件,断言扫描器非零退出,证明它真的会失败。
- **平台耦合的桩与 canary(2026-12-08 v2.16.0 发版 CI 实测,win-x64 连红两轮)**:
  1. self_check 的 canary 路径必须用 pathlib 拼接(`str(home / "probe" / "secret")`),不能用 f-string 拼 `{home}/probe/...` —— Windows 上产出「反斜杠家目录 + 正斜杠子路径」的混合分隔符形态,豁免前缀(纯反斜杠)的子串匹配匹配不上,CI 通用账户误报「应放行却报命中」;
  2. 打桩 `Path.home()` 时,POSIX 字符串在 Windows 的 pathlib 里变成**不带盘符**的 `\Users\xxx` —— 家目录正则的 POSIX 模式(要前导 /)与 Windows 模式(要盘符)都抓不到,canary 变成谁也匹配不上的字符串;桩必须按 `os.name` 给平台原生形态(Windows 带 `C:\` 盘符)。
  3. 通用口径:涉及**文件路径形态**的桩/canary/断言,一律用 pathlib 拼接与平台感知期望,不要手写字符串路径;发布前 `--self-check` 只在构建平台跑一次是不够的,全量测试矩阵里也要有「在两个平台都能绿」的用例(这正是 CI 全平台测试矩阵的价值——本机永远发现不了 Windows 形态的错)。
- **容器本身从未被扫**:dmg/pkg/exe 在扫描之后才生成;但 mac 的 `.pkg` 额外带 `distribution.xml`/`welcome.html`/`conclusion.html`/`icon.icns`,不在 `.app` 里、产物扫描看不见——这批由源码树扫描覆盖。
- 适用:任何「编译/打包会匿名化或压缩内容」的产物扫描场景。

## S3 发版与打包

### b站下载:发版链路上补三道闸(2026-11-30 TECH-02)

- **出包前跑全量 pytest**:此前 release.yml 的步骤是「版本对账 → 装依赖 → 构建 → 自检 → 上传 → 发布」,一次都没跑过测试——测试从未在 3.13 / Windows / Intel Mac 上跑过。现在出包前跑一次(各平台约 20–35 秒)。日常改动由 `ci.yml` 拦截,这一道保证「发出去的这一版测试是绿的」。
- **手动触发缺 version 明确失败**:原先从 VERSION 兜底。VERSION 是「仓库当前版本」,而手动触发往往是为了重打某个历史版本或试跑一条分支——静默兜底会让操作者以为发 2.12.0、实际出 v2.13.0 的包**并直接发布到 Releases**,错版本撤不回来。发布 tag 也改为从 VERSION 文件取,消除「对账用 A、发布用 B」的裂缝。
- **CI 上缺 node 必须失败**:pytest 用 node 驱动前端行为断言。CI 里 node 是 setup-node 钉死的,缺它说明环境坏了;静默 skip 等于把行为断言悄悄废掉。`tests/conftest.py` 的 `node_driver_factory` 按 `CI_NODE_REQUIRED=1` 区分「本地 skip / CI 失败」,并强制 utf-8 解码(Windows 默认 cp1252 解不了中文失败输出)。
- **版本口径**:Python 3.11+（yt-dlp 的 Requires-Python 是 >=3.11）,CI 在 3.11/3.13 验证。此前文档写 3.10+、CI 用 3.13、本机 3.14,三个口径互不一致。
- 适用:任何「发布链路靠人工清单兜底」的流程——清单会被跳过,闸门不会。

### b站下载发版流程(2026-11-17 v2.6.0 实跑)

- 用户说「打个包发一版」= 全套:①CHANGELOG 定版(## [vX.Y.Z] - 日期,补漏条目)→ ②README 首页版本行(> **vX.Y.Z**:一句话亮点)→ ③CHANGELOG 底部链接引用 [vX.Y.Z]: releases/tag/…(test_docs.py 契约,漏了必红)→ ④全量 pytest → ⑤git add -A && commit "release: vX.Y.Z"(带中文要点 body)→ ⑥git tag → ⑦git push origin main vX.Y.Z → ⑧nohup ./启动.command > log 2>&1 & disown 重启并 curl 探针验证。
- GitHub Release 页**现在会建**:workflow 里的「发布到 Releases」作业用 softprops/action-gh-release 把 tag 推上去并生成 Release(v2.11.0/v2.12.0/v2.13.0 都有页)。但它生成的标题只是 tag 名、正文只有一行 Full Changelog 链接——**发布物料要人写**:发版后用 `gh release edit <tag> --title "vX.Y.Z · 一句话亮点" --notes-file` 补成人读的标题与正文(正文直接从 CHANGELOG 对应版本段取)。这一步目前不在发版脚本里,别忘了。
- 版本号口径:未发布段有新功能/交互改版 → minor bump;CHANGELOG 的 v2.5.2~v2.5.5 曾长期只写不发,一次 commit 收口时 tag 只打最终号,中间段保留在 CHANGELOG 里作记录。
- 档位契约(2026-11-17 二轮改版后):UP/合集/收藏三处「自动下载」分段共用同一字典 quality.js AUTO_QUALITY_SEGMENTS ↔ up_list.QUALITY_CHOICES(订阅走 import 别名 UP_QUALITY_SEGMENTS;旧精确标签在 up_list._norm_quality/前端 normAutoQuality 读写归一,COLLECTION_QUALITY_CHOICES 双轨表已删除);手动下载独留旧精确标签下拉 quality.js QUALITY_OPTIONS ↔ index.html ab-quality(test_quality_choices_single_source 绑定)。改档位先看这套绑定,新档值别只加进一处。

## S4 测试纪律

### b站下载:测试曾经会读用户的浏览器 Cookie、还会推进用户的登录代际(2026-12-01 TECH-16)

- **两个真实污染源**(都在 `browser_cookies` / `bilibili_auth`):
  1. `browser_cookies._extract` 会真的让 yt-dlp 去解密**本机 Edge 的 Cookies 库**——读到的是用户的真实登录态,单次约 2 秒。测试读用户凭据本身就是问题,不只是慢。
  2. `bilibili_auth` 的 `SESSION_COOKIE_FILE` / `COOKIE_FILE` 指向真实 `data/`,测试里解析上下文会写 `data/auth-context.json`——实测把用户的 `generation` 推进了(认证代际变了,旧的在途请求会被判失效)。
- **桩打在哪很关键**:打在 `_extract`(**解密**那一步),不是 `extract_cookies`(后者是**被测对象**——`tests/test_browser_cookies.py` 逐条锁它的 profile 选择逻辑)。桩掉被测对象等于把被测行为换成桩行为,测试就成了自欺欺人。
- **提速的正确姿势**:把「等待」换成 0、把「外部读取」换桩,**不删断言、不放宽阈值**。governor 的接口间隔是**防风控的等待**不是被测行为;真正断言间隔数值的用例走 auto_refresh 自己的 `UP_INTERVAL`,不受影响。
- **Node 驱动的定时器同比缩放**:驱动等待与产品定时器同比例缩短(如 1/20),先后顺序与比例不变。被测语义是「等同一个事件到期」,不是「等够时长就假设它会发生」。
- 全量测试:41 秒 → 6.7 秒(用例数不变,858 条)。
- 适用:任何会读用户真实凭据、或靠真实等待的测试。


### b站下载:「未使用的导入」可能是测试挂载点——删导入前先 grep tests(2026-11-30 TECH-03)

- **规则**:`downloader.py` 等模块里看似未使用的导入,可能是 tests 用字符串路径挂桩的挂载点——`monkeypatch.setattr("app.downloader.resolve_playlist", ...)` 要求该名字在模块命名空间里真实存在;`test_storage.py` 还会用 `getattr(downloader, "_load_persisted")` 取源码做检查。删掉这类导入,测试会静默变红或检查失效,而 ruff 的 F401 只会报告它「未使用」。
- **现状**:已按 ruff 基线清零(TECH-03),挂载点统一用 `# noqa: F401` + 中文注释标注(如 `from parsing import resolve_playlist  # noqa: F401 tests/test_app.py:1778 批量下载挂桩`、`_load_persisted,  # noqa: F401 test_storage.py 源码检查挂载点`)。
- **怎么判断**:删任何 F401 前,先 `grep -rn "模块名.函数名" tests/`,字符串路径(`"app.downloader.xxx"`)和 `getattr` 都要查;命中的就是挂载点,加 noqa 注释,不删。
- **适用**:任何「静态检查报未使用」但删除会打红测试的场景;新增同类挂载点时,导入处随手加 noqa 注释登记契约。

### b站下载 前端改动的两个必查项（2026-11-11 修复轮实测）

- 该项目 tests/test_app.py 用「整个前端拼接包」的子串断言锁定大量实现细节（updateLibCount 必须 DOM 口径且不得引用 state.checked、hasVisibleChecks 必须含 DOM 查询串、.uc-auto.on 必须保留 accent-soft、fav-tag/uc-badge 追更中 类名、minmax 轨道公式等）。改前端前先 grep test_app.py 的相关断言，修复要与测试同步改（本次只动过 1 处 mgr 死类标记），改完跑 pytest 全量。
- 本机 Flask 服务（默认 5050）生产模式缓存 Jinja 模板：改 templates/index.html 后 curl 仍是旧 HTML，必须重启进程才生效；static/ 下 CSS/JS 是逐请求读盘、改完即生效。判断「样式没生效」先分清这两种路径。edit 工具在此环境不接受 replaceAll 参数，批量替换用带上下文的唯一匹配逐个改。

### b站下载:模板切片测试的锚点选择(2026-11-21 修 4 个存量失败)

- 规则:①测试切模板区间时锚点必须唯一——data-page="downloads" 侧栏导航与页区块都含,且导航里 history 排在 downloads 前,index(downloads):index(history) 切出空串;要用完整 "<div class=\"page\" data-page=\"...\">" 前缀。顶栏切片必须以 </header> 收口,无界 [:] 会把后续页区块包进去,「顶栏无 X」断言必炸。②HTML 注释会残留函数名,count 断言要数真实属性形态(onclick="..."),别数裸函数名。③改断言的批次交付前必须以落盘后的最终状态重跑全量 pytest——上一批记录「全绿」但 4 个测试实际必炸(切片锚点先天错),别把改前或局部绿当交付依据。
- 实例:topbar_pages 的 right 切片到 EOF 含下载页 newdl;downloads_head 用 data-page= 定位撞导航。test_auth 两处漂移:合集映射新增 uploader/uploader_mid 未同步期望;22014 实为重复关注(2026-11-17 实测,与 22013 同按幂等成功),错误样例改用白名单外 code。
- 适用:任何「slice 大文件/模板做子串断言」的测试;多轮改测试后的全量验证。

## S5 运维

### b站下载:DOM 桩不校验的浏览器约束会漏测(2026-12-01 PROD-04 浏览器实测)

- **实例**:快捷键说明弹窗 `buildShortcutsDialog()` 创建了 `<dialog>` 却**从未 append 到 document**。真实浏览器里 `showModal()` 对游离元素抛 `InvalidStateError`,按 `?` 完全没反应;而 Node 桩的 `showModal` 只是 `open = true`,21 条 pytest 全绿。
- **规则**:凡是依赖浏览器原生约束的调用(`showModal` 要求元素在文档里、`requestFullscreen` 要求用户手势、`requestPictureInPicture` 要求视频轨、`matchMedia` 的事件),桩必须把该约束**照实建模并抛错**,否则测的是桩的性格不是浏览器的。
- 本次修法:桩里 `showModal` 先断言 `doc.body.children.includes(el)`,并用「回退生产代码」反向验证驱动确实变红。
- 适用:任何「Node 最小 DOM 桩 + 真实浏览器」双轨的项目;尤其是创建后需挂载/需手势/需媒体就绪的 API。

### b站下载:后台进程的定时器会被系统延迟,状态必须如实说(2026-12-01 浏览器实测)

- **现象**:`nohup` 起的服务里,auto_refresh 调度线程在 `Event.wait(1800)` 中,到点 5 分钟仍未返回;系统无睡眠记录,线程存活(改间隔能立即唤醒并跑一轮)。判定为 macOS 对后台进程的定时器节流,不是代码死锁。
- **产品侧修法**:状态条在「`next_run_at` 已过点但没在跑」时明确写「已到点，等待执行」。旧文案把「下次检查」整段省略,用户只看到「上次检查 35 分钟前」,看不出异常。
- **排查要点**:线程栈里 `context_run → lock_PyThread_acquire_lock` 就是 `Event.wait`;区分「线程死了」与「定时器被延迟」用「改配置能否立即唤醒」——能唤醒就是后者。


### b站下载:清理残留文件是**永久删除**,不是废纸篓(2026-12-01 PROD-13)

- 口径:仓库没有 `send2trash` 依赖,既有的「删除记录 + 文件」也是 `unlink`。清理残留沿用同一口径,确认框必须写明「永久删除」——不要写成「移到废纸篓」。
- 识别规则只看文件名:`.part` / `.part-FragN` / `.ytdl` / `<stem>.temp.<媒体扩展名>`。正片与旁挂(`.srt`/`.jpg`)不是残留。
- 不误删三条:manifest 引用过的文件不算;**活跃任务**正在写的 `.part` 不算;终态任务留下的 `.part` **正是**要清的对象。
- 路径安全:API 只传相对路径;服务端逐个重新校验(在下载根内、普通文件、仍匹配规则、不属于活跃任务);不跟随符号链接;扫描与删除都不持有任务表锁。


### b站下载:完成通知跨平台 = macOS terminal-notifier / 其余平台常驻托盘(2026-12-01 PROD-17)

- 分发口在 `downloader._notify_done`:`darwin` 走 `_notify_done_macos`(pync 发行包里的 terminal-notifier,支持点击 Finder 显示);其余平台走 `_notify_done_desktop` → `desktop.notify`。
- 托盘由 `desktop.main()` 创建后 `register_tray(tray)` 登记,退出 `unregister_tray`;Windows 上 pystray 的 `Icon.notify` 就是 `Shell_NotifyIcon` 气泡/通知,零新增二进制。
- 打包态入口是 desktop.py(`__main__` 身份);downloader 必须先查 `__main__`,否则 `import desktop` 拿到第二份模块、看不到托盘(与 `_ffmpeg_detector` 同一个坑)。
- 通知失败在 desktop/downloader 各 catch 一次记日志,绝不能影响任务终态;不要改成抛异常或阻塞重试。浏览器模式(`python app.py`)没有托盘 → Windows 无通知,属预期;正式分发走桌面壳。

### b站下载:PyInstaller 冻结态下入口脚本只以 __main__ 身份存在(2026-11-30 TECH-12)

- 规则:打包形态下 PyInstaller 把入口脚本以 `__main__` 身份执行,**不会**把它注册成 `desktop` 模块——`sys.modules["desktop"]` 不存在,`sys.modules["__main__"].APP_VERSION` 才可读。任何「从 app.py 反查桌面壳模块属性」的写法都要连 `__main__` 一起查,否则**打包版静默失效**(源码形态下一切正常,最难发现的一类 bug)。
- 验证方式:用最小 PyInstaller 工程实测冻结态的 `sys.modules` 内容,而不是推理。本包正是这样查出 `__main__` 才是正确路径。
- 同坑:`app.py` **不得出现 `subprocess` 字样**(契约测试 `tests/test_filename_alignment.py::test_routes_have_no_hardcoded_platform_command` 锁死)——路由层不碰系统命令,统一走 `files` 的跨平台封装。要查 ffmpeg 之类的事,放在桌面壳。
- 打包通知:pync 的 `terminal-notifier.app` 要用 `collect_data_files("pync")` + `copy_metadata("pync")` 一起收——**copy_metadata 不能省**,没有 dist-info 时 `importlib.metadata.distribution("pync")` 抛 PackageNotFoundError,通知会静默失效。选它而不是 osascript,是因为 terminal-notifier 支持「点击通知在 Finder 中显示」。
- 适用:所有用 PyInstaller 打包且需要从应用内部读自身元数据的项目。

## S5 运维

### b站下载:服务器模式(Docker/NAS)部署要点(2026-12-01 ADR-0014)

- 三个环境变量缺一不可:`BD_HOST`(非回环监听)、`BD_ACCESS_TOKEN`(口令)、`BD_TRUSTED_HOSTS`(显式主机白名单);`config.validate_server_mode()` 在 `app.py __main__` 里做硬校验,缺任一 SystemExit。桌面壳(desktop.py)不走该校验,也不受这些变量影响。
- 守卫单点没变:Host 白名单 → Sec-Fetch-Site → Origin/Referer 同源 → 口令门,全在 `local_request_guard`;改守卫逻辑必须同时跑 `tests/test_server_mode.py` 与 test_app 的守卫区。
- 测试口令流:`BD_ACCESS_TOKEN` 非空时 curl/test_client 也要带 `Authorization: Bearer`(「三类来源头缺失放行」不豁免口令);`GET /?token=` 是唯一收查询串口令的路径,换成 cookie 后 302 回首页。
- Docker 冒烟命令(本机无 docker 时仍要给出):`docker compose up -d --build` → `curl -H "Authorization: Bearer <口令>" http://<可信主机>:5050/api/stats`;健康检查已内置(带口令自探 GET /)。

### b站下载:状态文件坏掉/超限时用户「历史凭空消失」且没有任何提示(2026-11-30 TECH-08)

- 规则:三件事曾经互相叠加——(a) `tasks.json` 语法或语义损坏时,`_load_persisted` 备份成 `.corrupt-*` 后**以空表启动**,界面零提示,用户的下载历史看起来凭空消失;(b) 超出容量上限时抛 `TaskStoreLoadError`,但 `app.py` 与 `desktop.py` 都不捕获,打包版直接崩在启动;(c) 旧 schema 迁移会写回文件,但「记录被改写过」只存在于日志。
- 修法:`storage` 里加模块级启动自检容器(`record_startup_notice` / `get_startup_notices`,只进内存不落盘——落盘会变成第二份真相源),`GET /api/health` 暴露;损坏备份由 `storage.read_json` 自己记,容量超限与 schema 迁移由 `taskstore._load_persisted` 补记两行。
- **SystemExit 有两种来源**:「已有另一个实例在跑」与「状态文件无法加载」都是 `SystemExit`,类型上分不开。靠 `storage.STARTUP_DATA_ERROR_MARKER` 标记区分:`app.py` 抛带标记的 SystemExit,`desktop.py` 按标记决定「弹系统提示」还是「开客户端窗口」。改这段时两处要一起改。
- 落盘强度:敏感文件(tasks/up_list/config/sess/auth-context)先 fsync 文件内容再 `os.replace`,替换后再 fsync 父目录;macOS 走 `F_FULLFSYNC`,卷不支持时降级普通 fsync。**fsync 失败不等于写入失败**——内容已经落盘,只是失去断电保护,返回 False 会把一次成功落盘报成失败,比丢掉断电保护更糟。
- 适用:任何「用户看不见的状态变化」;任何用异常类型区分不了两种语义的退出路径。

### b站下载:删除路径在网络盘上会冻住整张任务表——文件发现必须出锁(2026-11-30 TECH-09)

- 规则:`delete_tasks_detailed` 原先在 `_persist_lock → _tasks_lock` 内做 `resolve / glob / iterdir / is_file`。下载根落在网络盘、SMB 或已断开的外置盘上时,这些调用会把**整张任务表**冻住——SSE、进度钩子、`/api/tasks` 全部阻塞(不只是删除这一个请求卡住)。现在文件发现在锁外做,顺序:持全部 artifact 锁 → 短锁取快照 → 锁外发现 → 持锁写盘 → 删内存 → 锁外删文件。
- 顺带收紧:发现与写盘之间被**复活成活跃态**的任务,记录与文件都保留(旧实现会照样移除记录)。这是「不得扩大删除范围」的自然结果,不是新功能。
- 半成品识别:yt-dlp 合并被打断会留下 `<stem>.temp.<ext>`(来自 `yt_dlp.utils.prepend_extension`),它不进 manifest、只能靠文件名规则识别。规则只认「自己的 stem + `.temp.` + 媒体容器扩展名」——同 stem 的正片 `.mp4` 不匹配,别人的 temp 也不匹配。
- 源码契约测试会被函数拆分打破:用 `inspect.getsource(...)` 断言的用例(本项目在 `tests/test_app.py` 与 `tests/test_downloader.py` 都有)在把逻辑拆进 helper 后必须同步改断言位置,否则测的是旧位置。
- 适用:任何在表锁内做文件 IO 的路径;任何用 `inspect.getsource` 锁实现细节的测试。

### b站下载:Flask 模板缓存坑——改模板不重启=版本号白发(2026-11-16 对勾死区排障确认)

- app.py 是 debug=False + use_reloader=False,Jinja 编译缓存不查 mtime:改 index.html(含 ?v= 版本号)后不重启服务器,浏览器永远拿旧 HTML。11-16 对勾死区报障的第二层根源:上一批 pointer-events:none 修复+版本号 o 从未到达用户浏览器(服务器一直发 n)。排查口令:curl 首页 grep 版本号,与磁盘模板不一致=该重启了。
- 重启方式:./启动.command(自动优雅接管同项目旧实例、单实例锁、ready 后开浏览器)。从会话后台任务起的服务器必须 nohup ./启动.command > log 2>&1 & disown 脱离,否则会话结束可能带走用户服务器。

## S7 用户定稿的界面口径（原 user 记忆迁入）

### 前端设计终选落地(2026-11-10 第三轮补充)

- 从 4 个存活方向里选定 **B 站 Next 顶栏版**为正式重构基线(先做 A 左侧/B 顶部导航对比后用户落 B);指挥台保留待选,放映室/三舱淘汰。
- 正式重构已落地:templates/index.html + static/css/main.css 全量重写为顶栏版,**JS 层零改动**;7 个旧设计契约测试同步改写为锁定新设计。

### b站下载:改静态 JS 不需要重启服务器,也不需要版本号(2026-11-17 实测)

- 静态文件响应头是 Cache-Control: no-cache + ETag,浏览器每次都会回源校验,改 static/js/*.js 后用户刷新页面(F5)即拿到新代码;服务器只发磁盘文件,无需重启。
- 需要重启的只有:改 app.py(Python 进程代码)和改 templates/*.html(Jinja 编译缓存不查 mtime,见上一条缓存坑)。改完 JS 就去动 ?v= 版本号或重启属于多余动作。

### b站下载:yt-dlp 解析是进程级 CPU 大户,后台预热必须限并发(2026-11-17 实测)

- 单进程 Flask(threaded)里,一次 yt-dlp 解析占一个核秒级 CPU;前端「静默预热」功能若并发放开(曾 6 个并发),整进程被拖住,其它接口实测被堵 23.5s(搜索)。
- 修法三件套:①预热单飞(同一时间 1 个在途);②同一 URL 的解析只跑一次(online.resolve 曾对同一视频连跑两遍 yt-dlp,合并成 parse_video_with_info 一次两用);③重复请求走内存缓存(搜索 5min TTL,同词 1.6s→0.002s)。
- 通用结论:给这个项目加任何「后台预取/预热/自动刷新」时,默认限并发 + 去重 + 缓存,否则会互相拖慢。悬停/点击等用户主动操作的解析不受预热限流影响,走各自路径。

### 视频卡片信息层级定稿：标题后不放任何胶囊（2026-11-17 确认）

- **规则**：视频标题后不放任何衍生胶囊/标签（推荐理由、下载状态等都不要）；状态信息一律放封面（右上角角标体系）或元信息行。关注按钮做成名字后面的内联胶囊（与视频卡元信息行同款），不占封面控件条；长文本截断字段（如 UP 签名）要支持悬停即时气泡看全文。
- **证据/原因**：他先指出标题后「2w点赞」蓝胶囊与封面点赞胶囊重复，让我列全量清单后定稿「标题后面的胶囊全去掉，不要有胶囊」，并点名「下载状态本来就说好放封面右上角，标题后展示纯属多此一举」。
- **适用**：任何视频/UP/合集卡片类 UI；与「精简时不要删状态标记」「状态标记复用既有控件」同一条审查线——信息要有，但只放封面和元信息行两个位置。

### 订阅档位与交互定稿（2026-11-17 第二轮，修正「沙发」语义）

- **规则**：①「沙发」= **平铺的分段选择器**（一排胶囊点哪个切哪个），不是开关——他上一条消息里的「改成沙发的交互」被我误读成开关，这条消息纠正了。②订阅档位只选分辨率：不下载/最高/4K/2K/1080/720，去掉 60 帧独立档与音频；「最高画质」更名「最高」。③同分辨率默认最高帧率（有 144 用 144，没有看 60，再没有就是 30）；选了具体分辨率但没有时，自动降档到所选以下最高的可用档。④切换档位/关注后**列表位置不动**、停用或取关的卡片不立刻消失——即时生效但不重排，重排与移卡只发生在页面加载/刷新时。
- **证据/原因**：原话「统一一起做成沙发，平铺让我快速切换」「相当于只选择分辨率，至于帧率，相同分辨率默认选择帧率高的那个」「位置先不要动，取消关注的也不要立刻消失，而是当我页面刷新后消失」。
- **适用**：任何分段选择器交互与「快速切换」类控件设计；给他做列表管理类 UI 时，切换状态一律不重排当前位置。

### b站下载:搜索能力边界与提速空间(2026-11-17 二轮)

- B 站搜索接口没有「合集」类型 → 合集页不能搜全站,与收藏夹一样只按名称本地过滤(用户接受)。
- 新词首查物理下限 ≈ 上游 0.5-1s;提速三驾马车:前端会话缓存(0ms)→ 后端内存缓存(5min TTL)→ 连接池会话(每次省 0.05-0.15s)。
- requests.Session 接入:测试用 monkeypatch 替换顶层 requests.get,_get 里判断 `requests.get is not _requests_get` 被替换时让路给桩。
- sensitive 1.5s 间隔是风控参数,不在提速范围动(412=全局冷却10分钟)。

### 订阅档位修订：720 退役（2026-11-22 实测 quality.js）

- **规则**：修正「订阅档位与交互定稿(2026-11-17)」②——订阅档位现为 不自动下载/最高/4K/2K/1080/仅音频；720 档已退役（AUTO_LEGACY_QUALITY 把旧 720/720P/720P60/1080P60 选择归一到 1080），最低可选 1080，视频最高不足 1080 时按所选以下最高可用档下载。音频实际保留为「仅音频」档，并未去掉。
- **证据**：static/js/quality.js:15-24，与后端 up_list.QUALITY_CHOICES 绑定测试通过。
- **适用**：任何涉及该订阅档位列表的 UI/后端改动。

## S8 2026-12-07 复盘批次教训（解析/播放/运维/测试工具）

### b站下载:上游失败统一出口 UpstreamError(2026-12-07 执行 E)

- 规则:解析/上游调用失败一律抛 `request_governor.UpstreamError`(`RuntimeError` 子类),`app.api_errors` 翻 502 `upstream_error` 并附截断 300 字的上游原文;裸 `RuntimeError` 仍走 500 `internal_error`。
- **403 不走此出口**:403 属「直链被拒」,由取流侧重签处理;翻成 502 会掩盖可自愈的故障。搜索 429 走统一出口并带 `Retry-After`。
- 写测试时注意:桩抛 `RuntimeError` 与抛 `UpstreamError` 走的是两条响应路径,断言别混。

### b站下载:werkzeug ProxyFix 默认信任一跳 X-Forwarded-For(2026-12-07 执行 E)

- 规则:`ProxyFix` 不带参数时 `x_for=1`,等于把客户端可伪造的 `X-Forwarded-For` 当真实来源。本项目 `app.trusted_proxy_wsgi` 显式 `x_for=0, x_proto=1, x_host=1`,只在 `BD_TRUST_PROXY=1` 且监听非回环时套上;`BD_TRUST_PROXY` 与回环监听同时出现直接拒绝启动。
- 适用:任何给本机服务加反代信任的改动,先查 werkzeug 默认值再写。

### b站下载:备用直链回落只认节点级失败(2026-12-07 执行 B)

- 规则:playurl 每轨带 2 条备用直链;主直链**节点级失败**(连接失败/超时/5xx)才按序回落并粘住新节点;403 走重签不回落——两条路径混用会把「签名失效」误判成「节点坏」。
- 顺带修的锁序:`_purge_stale` 曾在锁内读认证上下文,压测表现为取流偶发卡死;改锁外读后消除。取流路径加任何共享状态读取前先确认锁序。

### b站下载:Docker 首启权限与验证路径(2026-12-07 执行 D)

- 规则:镜像白名单 COPY(`*.py`/templates/static/VERSION/入口脚本);入口 root 只 chown 挂载根目录(不递归——用户数据多了 `chown -R` 会拖慢首启)后 `setpriv --reuid=1000` 降权,`HOME=/home/bd`;非 root 环境直接 exec。
- 本机无 docker 的验证分两层:仓库侧 `tests/test_docker_assets.py` 静态契约(含 `sh -n`),CI `docker-smoke` 真实构建。改 Docker 输入别在本机猜,直接看 CI。

### b站下载:前端行为断言的反向变异验证(2026-12-07 执行 G)

- 规则:给 js_runner 场景补断言时逐条「反向变异」——把对应修复还原,确认该场景恰好变红,再还原回来;不做这一步,断言可能恒绿(锁了实现而不是行为)。
- 插测试锚点的坑:`tests/test_update_check.py` 的锚点若落进 `_Recorder` 类内部会把类切断;新用例统一加文件末尾。

### b站下载:except 打在包装层外会变成死代码——测试桩必须走生产包装链(2026-12-08 复盘 B2)

- 规则:上游调用被统一包装(`bilibili_api` 把 `requests.RequestException` 包成 `UpstreamError(... from exc)` 再抛)时,调用方的 `except requests.RequestException` 在**生产上永远接不到**——异常类型已被替换。
- 本次的坑:追更「网络异常 WARNING + 连续 2 次短路」的分支打在 `refresh_once`,测试桩直接抛裸 `ConnectionError`,全绿;生产里 `fetch_new → fetch_up_videos` 抛的是包装后的 `UpstreamError`,分支成死代码。**判定网不网络必须沿 `__cause__` 链找 requests 根因**(`_network_root`,深度封顶 8),消息文本不可靠。
- 通用口径:给「会包装异常的边界」下游写异常分支时,测试桩必须复刻生产包装形态(`raise UpstreamError(...) from exc`),或者直接对包装函数集成;只测裸异常等于没测。
- 适用:任何「统一错误出口 + 调用方分类处理」的两层结构。

### b站下载:多 profile 同账号的会话抖动——profile 选择要粘滞优先(2026-12-08)

- 现象:`browser_cookies` 按 Cookies 库 mtime 选 profile,同一 B 站账号在 Default 与 Profile 2 都登录时,cookiejar 每 300 秒缓存一过期就在两套 SESSDATA/buvid 之间抖动(data/app.log 实测 2026-12-07 一天切换 16 次),设备身份不稳;auth-context.json 未变说明账号没换,抖动全在缓存层之下。
- 修法:`extract_cookies` 改粘滞优先——先单独探测上次解析到登录态的 profile(`_profile_cache["sticky"]`),仍带 SESSDATA 直接复用(日志带「粘滞」后缀便于区分);失效(失去登录态/提取异常)才按 mtime 序重选并更新记录。无登录态的兜底结果**不进粘滞**,否则「没人登录」的稳态每轮多做一次探测。
- 测试要点:conftest 的 autouse fixture 对整个 `_profile_cache` dict 做 monkeypatch,粘滞记录放进同一个 dict 就**自动获得跨用例隔离**,不用改 conftest;行为测试用 `tried` 探针锁「只探测粘滞 profile」与「先粘滞后回退」的探测序列,而非只断返回值。
- 适用:任何「多来源凭据/身份按最近使用时间挑选」的选择逻辑——mtime/最近活跃只适合做**初次**选择与失效回退,稳态必须显式粘滞。

### b站下载:全量落盘的 set_config 会把启动钳制漂成永久配置(2026-12-08 复盘 F1)

- 规则:配置文件是**用户设置**的真相;运行时值可能被启动钳制临时修正(下载目录建不出来回退默认值)。`set_config` 落盘必须只写本次 patch 通过校验的字段,不得把全部运行时值序列化写回——否则启动回退后,用户改任何设置都会把回退路径永久写进配置(自检文案写着「本次已回退」,实际成了永久改写)。
- 修法:`accepted` 只收 patch 里通过 `_parse_value` 的字段,`cur.update(accepted)` 后写盘;运行时值只更新 accepted 对应的全局。
- 适用:任何「启动期对配置做安全修正 + 运行期可写回」的结构,写回范围永远 ≤ 用户本次提交的范围。

### 工具坑:run_code 模板串里的反引号与 ${ 求值(2026-12-07)

- `tools.edit`/`tools.write` 的内容写在 JS 模板字符串里时,裸反引号会提前终止字符串、`${` 会被求值,表现为诡异的 `not a function` 且**其后的编辑静默不执行**;必须转义。长内容优先用单引号字符串数组 `join("\n")`,反引号无需转义,最稳。
