#!/usr/bin/env python3
"""Build the one-page security design poster as editable SVG and vector PDF.

Run from any directory: python3 docs/lrk/figs/src/security-goals-poster.py
Requires reportlab and the system Droid Sans Fallback / DejaVu Sans fonts.
Preview: pdftoppm -scale-to 1980 -singlefile -png <output.pdf> <output-prefix>
"""
from pathlib import Path
from html import escape
import math

from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A3

OUT = Path(__file__).resolve().parent.parent
FONT = '/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf'
pdfmetrics.registerFont(TTFont('CJK', FONT))
pdfmetrics.registerFont(TTFont('Latin', '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'))
W, H = 1400, 1980
INK = '#152E3F'
MUTED = '#4C6372'
TEAL = '#087B72'
PALE = '#EAF6F2'
BLUE = '#215CC0'
BLUE_PALE = '#EDF3FD'
RED = '#AF4640'
RED_PALE = '#FCF0EC'
LINE = '#D5E1E6'
WHITE = '#FFFFFF'
BG = '#F3F6F7'
pdf = canvas.Canvas(str(OUT / '34-security-goals-poster.pdf'), pagesize=A3)
pdf.setTitle('Xenomai 安全改造：从实时调度到受保护的实时执行')
pdf.setAuthor('EVL × LKL 项目设计讨论')
pdf.scale(A3[0] / W, A3[1] / H)
svg = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" role="img" aria-labelledby="title desc">',
       '<title id="title">Xenomai 安全改造：安全目标、保护方法与完整样例</title>',
       '<desc id="desc">一页中文技术海报。对照原版 EVL 与受保护的目标系统；包括强攻击模型、四层防护、1 毫秒控制任务样例、故障验收和实现状态。所有安全保证标为设计目标。</desc>']


def rect(x, y, w, h, fill=WHITE, stroke=None, r=16):
    pdf.setFillColor(HexColor(fill))
    if stroke:
        pdf.setStrokeColor(HexColor(stroke))
    pdf.setLineWidth(1.2)
    pdf.roundRect(x, H-y-h, w, h, r, stroke=int(bool(stroke)), fill=1)
    svg.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{r}" fill="{fill}" stroke="{stroke or "none"}" stroke-width="1.2"/>')


def font_for(ch):
    return 'Latin' if ord(ch) in pdfmetrics.getFont('Latin').face.charWidths else 'CJK'


def text_width(value, size):
    return sum(pdfmetrics.stringWidth(ch, font_for(ch), size) for ch in value)


def txt(x, y, value, size=20, color=INK, align='left'):
    # y is a top coordinate; baselines are shared by both vector outputs.
    baseline = y + size * .86
    pdf.setFillColor(HexColor(color))
    width = text_width(value, size)
    assert x-width*(align == 'right') >= 0, (x, value)
    assert y + size <= H, (y, value)
    cursor = x - width * {'left': 0, 'center': .5, 'right': 1}[align]
    assert cursor + width <= W, (value, cursor + width)
    for ch in value:
        font = font_for(ch)
        pdf.setFont(font, size)
        pdf.drawString(cursor, H-baseline, ch)
        cursor += pdfmetrics.stringWidth(ch, font, size)
    anchor = {'left': 'start', 'center': 'middle', 'right': 'end'}[align]
    svg.append(f'<text x="{x}" y="{baseline}" font-family="Noto Sans CJK SC,Microsoft YaHei,Droid Sans Fallback,sans-serif" font-size="{size}" text-anchor="{anchor}" fill="{color}">{escape(value)}</text>')


def lines(x, y, values, size=19, leading=29, color=INK):
    for i, value in enumerate(values):
        txt(x, y+i*leading, value, size, color)
    return y + len(values)*leading


def wrap(value, width, size):
    result, line = [], ''
    for ch in value:
        if line and text_width(line+ch, size) > width:
            result.append(line)
            line = ch
        else:
            line += ch
    if line:
        result.append(line)
    return result


def para(x, y, value, width, size=19, leading=28, color=INK, max_bottom=None):
    rows = wrap(value, width, size)
    bottom = y + (len(rows)-1)*leading + size
    assert max_bottom is None or bottom <= max_bottom, (value, bottom, max_bottom)
    lines(x, y, rows, size, leading, color)
    return bottom


def line(x1, y1, x2, y2, color=LINE, width=2, dash=False):
    pdf.setStrokeColor(HexColor(color))
    pdf.setLineWidth(width)
    pdf.setDash(5, 5) if dash else pdf.setDash()
    pdf.line(x1, H-y1, x2, H-y2)
    pdf.setDash()
    svg.append(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color}" stroke-width="{width}"' + (' stroke-dasharray="5 5"' if dash else '') + '/>')


def arrow(x1, y1, x2, y2, color=TEAL, width=2.4):
    line(x1, y1, x2, y2, color, width)
    a = math.atan2(y2-y1, x2-x1)
    for delta in (-.5, .5):
        line(x2, y2, x2-10*math.cos(a+delta), y2-10*math.sin(a+delta), color, width)


def section(y, n, title, detail=None):
    rect(48, y, 36, 32, TEAL, r=8)
    txt(66, y+5, n, 19, WHITE, 'center')
    txt(96, y+1, title, 25)
    if detail:
        txt(1352, y+6, detail, 16, MUTED, 'right')


def label(x, y, w, value, fill, color):
    rect(x, y, w, 30, fill, r=7)
    txt(x+w/2, y+5, value, 16, color, 'center')


rect(0, 0, W, H, BG, r=0)
rect(0, 0, W, 210, INK, r=0)
txt(48, 31, 'XENOMAI 4  /  EVL × LKL  /  Z · z', 18, '#A9DAD4')
txt(48, 72, '从实时调度，到受保护的实时执行', 43, WHITE)
txt(48, 137, 'Linux 可被攻破；关键任务仍须守住状态、控制流与截止时间。', 24, WHITE)
txt(48, 176, '设计共识草案 · 2026-11-16    ｜    本页描述目标架构，不代表现有版本已实现全部保证', 16, '#C4D8E2')

# 01: threat and security properties
section(232, '01', '安全目标', '适用前提：可信启动、可信硬件与固件；关键应用及最小底座经过审查')
rect(48, 278, 1304, 116)
txt(69, 295, '攻击者', 21, RED)
para(170, 293, '可劫持 Linux 内核控制流、操纵 z 内存、伪造或重复请求、停止服务。阻止绕过门执行敏感操作是防御结果，不是假设攻击者自律。', 1154, 19, 27, max_bottom=354)
line(70, 353, 1330, 353)
txt(70, 365, '保护完整性：代码 / 数据 / 上下文', 19, TEAL)
txt(505, 365, '保护时间：不等待 z 推进', 19, TEAL)
txt(932, 365, '故障时：继续运行或按时降级', 19, TEAL)

# 02: comparison
section(418, '02', '原版是什么样，我们要改成什么样', 'stage 决定调度；Z/z 决定信任。inband 中的可信门也必须受保护。')
rect(48, 466, 640, 358)
rect(712, 466, 640, 358)
label(68, 482, 190, '原版 EVL 的典型模型', RED_PALE, RED)
label(732, 482, 202, '本项目的目标模型', PALE, TEAL)

rect(68, 528, 600, 83, BLUE_PALE, r=10)
txt(86, 541, '同一 Linux 应用 / 地址空间', 21, BLUE)
txt(86, 574, '普通线程创建 → attach → 实时线程可在 ib / oob 间切换', 18)
arrow(368, 614, 368, 635, MUTED)
rect(68, 640, 289, 66, PALE, r=10)
rect(379, 640, 289, 66, RED_PALE, r=10)
txt(212, 652, 'EVL：调度与实时服务', 19, TEAL, 'center')
txt(212, 679, '优先于 Linux 执行', 17, MUTED, 'center')
txt(523, 652, 'Linux：任务与资源管理', 19, RED, 'center')
txt(523, 679, '仍可影响应用内存与底层状态', 17, MUTED, 'center')
arrow(378, 674, 358, 674, RED)
lines(70, 727, ['有实时 API 使用约束，但没有针对恶意 Linux 的完整隔离。',
                 'attach 不会验证应用历史；oob 也不等于内存已受保护。',
                 '普通 Linux 系统服务通常使调用线程回到 inband。'], 18, 27)

rect(732, 528, 600, 106, PALE, TEAL, r=10)
txt(750, 540, 'Z  可信实时执行', 22, TEAL)
txt(750, 575, '关键应用：代码、私有数据、栈、寄存器上下文', 18)
txt(750, 603, 'EVL 核心 + 必要 helper + 可信中断 / 时钟 / I/O 路径', 18)
rect(942, 645, 180, 35, INK, r=8)
txt(1032, 652, '可信门 · 校验与限额', 17, WHITE, 'center')
arrow(1032, 645, 1032, 635)
arrow(1032, 681, 1032, 694)
rect(732, 697, 600, 59, RED_PALE, r=10)
txt(750, 707, 'z  Linux 内核 / 日志 / 界面 / 普通网络服务', 19, RED)
txt(750, 734, '只经受控接口交换信息，不拥有 Z 的状态和保护配置', 17)
txt(733, 777, '同一 CPU：实时任务优先，空闲时间交给 Linux。', 19, TEAL)

# 03: four mechanisms
section(846, '03', '安全方法：边界改造与强制执行缺一不可')
cards = [
    (48, 894, 'A', '切断依赖',
     ['可信状态私有化；跨域输入复制、校验。',
      '拆分 z / Z 的锁与 metadata；通知异步转交。',
      '可信门可持 Z 锁，但持锁推进不依赖 z。',
      '等待者数量、嵌套锁和调用成本必须有界。']),
    (712, 894, 'B', '保护完整执行状态',
     ['可信配置启动；在应用首次执行前建立保护。',
      '保护内核与应用的代码、数据、栈和上下文。',
      '页表 / PKS / 其他硬件机制按平台组合选型。',
      '保护物理页的全部映射，阻断别名与 DMA 绕过。']),
    (48, 1083, 'C', '收回敏感操作',
     ['敏感指令与保护配置更新只允许经可信门。',
      '扫描所有可执行字节，包括非对齐与跨页组合。',
      '代码写保护；新代码与运行时修改须重新验证。',
      '门须防中途跳入，并保护返回、中断和异常路径。']),
    (712, 1083, 'D', '守住实时执行机会',
     ['硬中断、时钟、关键设备控制纳入可信底座。',
      '限制请求频率、缓冲容量与处理预算。',
      '拒绝无限等待 Linux；超限时丢弃、拒绝或降级。',
      '共享缓存 / 内存干扰另行分析；扫描不能替代它。']),
]
for x, y, number, title, body in cards:
    rect(x, y, 640, 171)
    label(x+20, y+16, 32, number, PALE, TEAL)
    txt(x+65, y+16, title, 22)
    for i, content in enumerate(body):
        assert text_width(content, 18) <= 600, content
        txt(x+20, y+55+i*26, content, 18, MUTED)

# 04: complete example, life cycle and failures
section(1278, '04', '完整样例：每毫秒一次电机控制', '样例周期与截止时间均为 1 ms：设计参数，尚非实测结果')
rect(48, 1326, 1304, 359)
steps = [
    ('① 可信创建', ['受保护配置指定任务与预算', '准备内存 / 栈 / 实时设备', '建立 Linux 任务与 EVL 状态']),
    ('② 实时运行', ['传感器 → 控制算法 → 执行器', '只走经审查的 oob 服务路径', '不等待文件、网络或普通驱动']),
    ('③ 异步 Linux 协作', ['状态经 xbuf / proxy 输出', 'Linux 做界面、日志和上传', '命令经门校验、限额后接纳']),
    ('④ 故障与退出', ['超时或通信异常：按策略降级', '停止输出并撤销可信访问', 'Linux 清理不阻塞其他实时任务']),
]
for i, (title, body) in enumerate(steps):
    x = 68 + i*322
    rect(x, 1344, 298, 132, PALE if i != 2 else BLUE_PALE, r=10)
    txt(x+15, 1357, title, 21, TEAL if i != 2 else BLUE)
    lines(x+15, 1394, body, 17, 25)
    if i < 2:
        arrow(x+300, 1408, x+319, 1408, MUTED)
txt(70, 1479, '② 持续控制，③ 异步辅助，④ 由可信侧触发；关键循环不等待 Linux 完成，也不以 Linux 释放资源为退出前提。', 12, MUTED)
line(70, 1493, 1330, 1493)
txt(70, 1508, '攻击 / 故障注入', 19, RED)
txt(548, 1508, '目标行为与验收', 19, TEAL)
rows = [
    ('日志消费者卡住 / 缓冲区填满', '日志丢弃或返回失败；控制周期不能跟着等。'),
    ('改写控制状态 / 跳进敏感指令 / 恶意重映射', '访问或操作被阻断；检查状态完整性与门的返回路径。'),
    ('非法参数 / 请求洪泛 / Linux CPU 忙循环', '拒绝或限额；可信抢占有效，在约定干扰下检查截止时间。'),
    ('Linux 失联 / 缺少新的有效命令', '可信侧自行检测超时，按应用定义进入预定状态。'),
]
for i, (left, right) in enumerate(rows):
    y = 1542 + i*31
    txt(70, y, left, 17)
    txt(548, y, right, 17)
txt(70, 1670, '仅在可信输入与设备链成立时保证控制流程；数值合法不代表命令可信，业务授权仍需单独设计。', 14, MUTED)

# 05: boundaries and actual implementation status
section(1706, '05', '承诺边界与当前进度')
rect(48, 1752, 640, 146)
rect(712, 1752, 640, 146)
txt(68, 1766, '目标边界', 21)
lines(68, 1800, ['不保证 Linux 服务可用，不把普通 Linux 调用变成实时调用。',
                 '不承诺修复可信应用自身的逻辑漏洞或抵御硬件 / 固件失陷。',
                 '第一版：静态关键任务；关键循环不切入 Linux。',
                 '时间保证需资源上限与干扰分析，不能仅凭压力测试。'], 17, 23)
txt(732, 1766, '已做部分改造 ≠ 已完成安全隔离', 21, TEAL)
lines(732, 1800, ['已有：通知中继、xbuf / proxy 拆分、thread 路径截断与权限收紧。',
                  '待做：应用保护、可信创建、硬件隔离、敏感操作门与扫描。',
                  '待验：故障处理、完整锁链、时间上界及攻击绕过测试。',
                  '“已 attach”不足以证明可信身份，现有控制策略仍需强化。'], 16, 23)

txt(48, 1920, '依据：EVL 官方模型 [1] · Z/z 方法 [2] · Nested Kernel [3] · ERIM 二进制检查 [4]', 15, MUTED)
txt(48, 1944, '[1] v4.xenomai.org/overview/   [2] docs/lrk/26-zz-method.md   [3] nestedkernel/PerspicuOS   [4] USENIX Security 2019 ERIM', 13, MUTED)
txt(1352, 1920, '设计目标 / 未完成部署', 15, TEAL, 'right')

links = [
    (48, 1942, 300, 1965, 'https://v4.xenomai.org/overview/'),
    (655, 1942, 958, 1965, 'https://github.com/nestedkernel/PerspicuOS'),
    (958, 1942, 1352, 1965, 'https://www.usenix.org/system/files/sec19-vahldiek-oberwagner_0.pdf'),
]
for x1, y1, x2, y2, url in links:
    pdf.linkURL(url, (x1, H-y2, x2, H-y1), relative=1, thickness=0)
    svg.append(f'<a href="{escape(url)}"><rect x="{x1}" y="{y1}" width="{x2-x1}" height="{y2-y1}" fill="transparent"/></a>')

svg.append('</svg>')
(OUT / '34-security-goals-poster.svg').write_text('\n'.join(svg)+'\n', encoding='utf-8')
pdf.showPage()
pdf.save()
print('Created', OUT / '34-security-goals-poster.svg')
print('Created', OUT / '34-security-goals-poster.pdf')
