# 潮汐剧场 · 3D 接触实验

双击 index.html。桌面浏览器需 WebGL 2。保留相邻的 ../shift 目录，复用了其样式、天际线和模拟市场。关闭 WebGL 时有二维版入口。无需联网或启动后端。刷新会清空本局。

## 观察顺序

1. 先看一次入场。休息室的 PATCH 从沙发起身，镜头经过侧面到肩后，支点接入行情下沿。进场时市场未开始；进入后每秒推进。回休息室暂停本地练习。二次进入可直达，实验台可重放。
2. 在实验台打开“显示碰撞体”。绿色框是行情托面，红色框是脚底探针。左侧小图把深度画到横轴，向左表示远离镜头。打开实验台，拖进度条到约 62%、74%、88%，观察接触、脱离和再接触。滑杆只重放进场，不回滚账户。
3. 进入交易室，在实验台分别试“下沉支点”“抽走支点”。观察相同的屏幕投影下，抽走时深度差导致脚底穿过原高度，落到黄黑托台。安全托台在支点复位后主动弹回角色。实验中下方合约与账户会暂时移开；正式交易不应移动确认按钮。
4. 点“情报”花 10 个模拟信用点取得阅读权，回到同一份收藏可引用 AXI 起草。只有一张样卡。引用为当前草稿增加界面来源标记并要求重新核对，不改变触发规则，不代表凭证可进入生产合约。切到“资产”查看支出，再回看板检查草稿。用鼠标选中第七行，实验台注入并发压力，焦点应保留。
5. 若只想看市场，可略过所有演出。委托、部分成交、合约语法、行情和音效沿用[二维实验](../shift/README.md)。实验台注入只在局内生效。这里没有真实模型、真实交易或长期存档。

## 旧前端怎样影响空间

对照 [App 路由](../../frontend/src/App.tsx)、[Layout](../../frontend/src/app/Layout.tsx) 和 [DashboardPage](../../frontend/src/pages/DashboardPage.tsx)。路由存在不代表都在顶栏展示。本次以旧导航的看板、情报、资产三条主路径试验，不修改 React 前端。

| 旧页面 | 本次空间选择 | 留待后续 |
|---|---|---|
| menu、onboarding | 房间承担主要入口，先聚焦人物 | 房间选择、随机身份、读档、设置 |
| dashboard | 常驻新闻、市场、委托、合约、账户、输入。市场下沿提供一个三维支点 | 原九个组件中的独立自选、摘要、广播暂合并。旧版窗口聚焦与小屏重排仍需验证 |
| market、trade | 同屏观察、交易。切换标的沿用本局报价和挂单 | 全屏行情、K 线、完整深度和多单 |
| news | 读取权购买、收藏和引用合约共用底部展开区，行情上移，人物随平台移动 | 旧版传播、变造、压制、转售及服务端权限。样例正文在本地，仅供演示 |
| account | 提供明细，数据与看板同源。切换视图不重启市场 | 历史估值、更多资产及查询 |
| contracts、contracts/:contractId | 草稿保留在原 DOM，暂不做路由式详情 | 多合约查询、签署历史及证据 |
| chat、hosting | 只保留本地关键词交流 | 托管授权独立于对话，不能用演出启停 |
| studio/news | 不放进交易室 | 内容制作工具保持独立，不能当成玩家情报入口 |

## 实验局限和复核

- Three.js 渲染透视相机、角色、房间和碰撞调试框。HTML 面板用相机投影后的中心和缩放近似对齐，侧视时并非逐像素贴合。房间切出时用天际线过渡。市场下沿和脚底在工作视角共享设计坐标。入场和退场是可拖动的正反时间线，摆臂、转身、行情滑梯仍属动画。
- simulation.js 按 1/120 秒步长计算竖向重力、水平和纵深范围重合、脚底跨越运动顶面的接触。只处理单向托面和安全托台，人物不具备全身刚体、摩擦、手部抓握或物理布料。滑梯按历史采样插值，不属碰撞测试。旧版支点方案和新版实验均未通过真人观感验收。
- 从此目录运行 node check.cjs --physics 检查入场采样、两类失足及横向越界。安装 Playwright 且有桌面 Chrome 时运行 node check.cjs，追加导航、购买、编辑和进度控制回归。验收目标见[第 16 章](../../设计/16-常驻终端与秘书连续演出验收.md)。
- three.min.js 为 three 0.180.0 的本地裁剪包，许可证见 THREE-LICENSE.txt。重打包时在装有该版本的临时目录用 esbuild 处理下列入口，参数为 --bundle --minify --global-name=T --outfile=three.min.js。

```js
export {WebGLRenderer,Scene,Color,PerspectiveCamera,Group,Mesh,MeshStandardMaterial,MeshBasicMaterial,DirectionalLight,HemisphereLight,BoxGeometry,CylinderGeometry,TorusGeometry,SphereGeometry,Vector3,DoubleSide,Box3,Box3Helper,Matrix4} from "three"
export {RoundedBoxGeometry} from "three/addons/geometries/RoundedBoxGeometry.js"
```
