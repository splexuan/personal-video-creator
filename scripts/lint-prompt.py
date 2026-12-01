#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""lint-prompt.py —— 提示词交付前的机械检查

只查"不需要判断力、但最容易漏掉"的项目，判断力留给提示词自检与看片。

检查项（共 16 类）：
  1 模板残留：使用说明、提示语、方括号占位符
  2 时间戳：是否连续（1 秒内缝隙给警告、更大断档判失败）、结尾是否等于声明时长
  3 素材标签：编号是否从 1 连续、数量是否与实际上传数一致、有没有无依据的 @1 写法
  4 多素材指派：有没有用"分别是"句式（官方点名的失败写法）
  5 字段标题：字段名是否还在用 【】（与画面字幕同符号；会先区分字段与字幕）
  6 画面字幕：【】 字幕是否过长（句中字数越多越容易多字、错字）
  7 空栏目：只剩字段名、没有内容的行
  8 台词：{} 内超过 30 字的句子（字幕与配音都容易出错）
  9 负向约束：是否集中在结尾，而不是散在前半段
 10 约束冲突：写了"不要字幕／不要台词／不要音乐"，正文里却还有对应内容
 11 平台上限：按入口版本核对时长与素材数（默认 2.0 是 4–15 秒、9 图、3 视频、3 音频；
    2.5 是 4–30 秒、30 图、10 视频、10 音频；不声明版本按默认的 2.0 口径）
 12 动作片（--action）：禁用静态词、动作动词粗估
 13 入口版本（--version）：默认 2.0，正文里的绝对时间区间判失败；显式指定 2.5 才改按首尾相接检查
 14 约束计数：负向约束里有没有"第 N 个镜头"这类模型数不了的元指令
 15 约束条目：负向约束条目超过 8 条时提示精简成组
 16 约束重复：负向约束条目与正文说同一件事时提示删掉一处

用法：
    python lint-prompt.py draft.txt
    python lint-prompt.py draft.txt --duration 12 --images 2 --action
    python lint-prompt.py draft.txt --beats        # 生活/对白戏：查一拍是否塞了多个动作
    python lint-prompt.py draft.txt                 # 默认按 2.0 查：正文只写镜头顺序，不写绝对秒数
    python lint-prompt.py draft.txt --version 2.0  # 显式 2.0：同上
    python lint-prompt.py draft.txt --version 2.5  # 2.5 入口：整数秒时间戳可响应，改查首尾相接
    python lint-prompt.py --selftest

退出码：0 = 无阻断问题；1 = 有 FAIL；2 = 参数或文件错误。

边界：本脚本只判"形式"，不判"好不好看"。密度是否真够、受力对不对、身份会不会漂，
仍需 prompt-self-check 与成片核对；动作动词计数只是粗估，不等于动作单元数。
默认入口是 Seedance 2.0：不声明版本时按 2.0 查，正文里的绝对时间区间判失败。
用户明确指定 2.5 时加 --version 2.5，改按 2.5 的时间轴与平台上限检查。"""

import os
import re
import sys

PASS, WARN, FAIL = "PASS", "WARN", "FAIL"

# 入口版本：默认 2.0（按镜头顺序工作、不响应正文里的绝对秒数）；
# 用户明确指定 2.5 时才用 2.5（响应整数秒时间戳）
VERSIONS = ("2.0", "2.5", "unknown")
DEFAULT_VERSION = "2.0"

# 各版本的平台硬上限。数值来自官方文档，不是本脚本的经验值：
#   2.0 —— 火山方舟 2.0 教程 82379/2291680 与字节 2.0 发布文：9 图 / 3 视频 / 3 音频；
#          2.0 提示词指南 82379/2222480：单次 4–15 秒（时长由入口参数给）。
#   2.5 —— 官方 2.5 提示词指南 82379/2607689：30 图 / 10 视频 / 10 音频，单次 4–30 秒。
# 见 references/platform-notes.md 第一节与第七节。
PLATFORM_LIMITS = {
    "2.0": {"dur_max": 15, "images": 9, "images_rec": 5, "videos": 3, "audios": 3},
    "2.5": {"dur_max": 30, "images": 30, "images_rec": 8, "videos": 10, "audios": 10},
}
# 不声明版本时按默认版本（2.0）取数；显式声明 2.5 时才放宽
DEFAULT_LIMITS = "2.0"


def read(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


def _to_sec(tok):
    if ":" in tok:
        mm, ss = tok.split(":")
        return int(mm) * 60 + float(ss)
    return float(tok)


def extract_ranges(text):
    """返回 [(start, end, 原文), ...]。
    支持 [mm:ss-mm:ss]、00:00.0–03.0、0-4s、0—4 秒、第 3 秒到第 7 秒。"""
    found = []

    # 行首时间码：00:00.0–03.0 或 03.0–07.5（不带单位，靠行首位置排除 24–70mm）
    for line in text.split("\n"):
        m = re.match(r"\s*((?:\d{1,2}:)?\d{1,2}(?::\d{2})?(?:\.\d{1,2})?)\s*[–—~-]\s*"
                     r"((?:\d{1,2}:)?\d{1,2}(?::\d{2})?(?:\.\d{1,2})?)(?=\s|$)", line)
        if not m:
            continue
        try:
            a, b = _to_sec(m.group(1)), _to_sec(m.group(2))
        except ValueError:
            continue
        if b > a and b <= 1800:
            found.append((a, b, m.group(0).strip()))

    # 00:00.0–00:01.1（带小数的分:秒）
    for m in re.finditer(r"(\d{1,2}):(\d{2})(?:\.(\d{1,2}))?\s*[–—~至-]\s*(\d{1,2}):(\d{2})(?:\.(\d{1,2}))?", text):
        a = int(m.group(1)) * 60 + int(m.group(2)) + (float("0." + m.group(3)) if m.group(3) else 0)
        b = int(m.group(4)) * 60 + int(m.group(5)) + (float("0." + m.group(6)) if m.group(6) else 0)
        if b > a:
            found.append((a, b, m.group(0)))

    for m in re.finditer(r"\[\s*(\d{1,2}):(\d{2})\s*[-–—~至]\s*(\d{1,2}):(\d{2})\s*\]", text):
        a = int(m.group(1)) * 60 + int(m.group(2))
        b = int(m.group(3)) * 60 + int(m.group(4))
        found.append((a, b, m.group(0)))

    # 0-4s / 0—4 秒 / 8 秒到 11 秒；单位可以只写在后一个数字后
    for m in re.finditer(r"(\d{1,3}(?:\.\d+)?)\s*(?:s|秒)?\s*[-–—~至]\s*(\d{1,3}(?:\.\d+)?)\s*(?:s|秒)"
                        r"(?!\s*(?:后|之后|以后|左右|以内|内))", text):
        a, b = float(m.group(1)), float(m.group(2))
        if b > a and b <= 1800:          # 排除 2008-2012 这类年份
            found.append((a, b, m.group(0)))

    for m in re.finditer(r"第\s*(\d+(?:\.\d+)?)\s*秒\s*(?:到|至|—|-|~)\s*第?\s*(\d+(?:\.\d+)?)\s*秒", text):
        found.append((float(m.group(1)), float(m.group(2)), m.group(0)))

    seen, uniq = set(), []
    for a, b, raw in found:
        key = (round(a, 2), round(b, 2))
        if key in seen:
            continue
        seen.add(key)
        uniq.append((a, b, raw))
    return uniq


DUR_LABEL = r"(?:总时长|成片时长|全片时长|片长|时长|视频长度)"
DUR_EXCLUDE = re.compile(r"(?:参考|原片|样片|素材|对比)\S{0,4}$")


def declared_duration(text):
    """只认明确声明，不猜。宁可返回 None（只给 WARN），也不抓错数字触发 FAIL。"""
    for m in re.finditer(DUR_LABEL + r"\s*[：:为]?\s*(\d+(?:\.\d+)?)\s*秒", text):
        head = text[max(0, m.start() - 8):m.start()]
        if DUR_EXCLUDE.search(head):
            continue
        return float(m.group(1)), m.group(0), True
    for pat in (r"(?:生成|做|制作|拍)一(?:条|支|个)\s*(\d+(?:\.\d+)?)\s*秒",
                r"(?:本次|成片|目标|完成片)\s*(?:时长)?\s*[：:为]?\s*(\d+(?:\.\d+)?)\s*秒"):
        m = re.search(pat, text)
        if m:
            return float(m.group(1)), m.group(0), True
    # 兜底：取第一个未被"参考/原片/样片"修饰的 N 秒。开头通常就是规格行；
    # 时间轴里的"8—15 秒"排在后面，不会被误当成总时长。
    cands = [m for m in re.finditer(r"(\d+(?:\.\d+)?)\s*秒", text)
             if not DUR_EXCLUDE.search(text[max(0, m.start() - 8):m.start()])
             and not re.match(r"\s*(?:起|后|之后|时|左右|以内|内)", text[m.end():m.end() + 3])]
    if cands:
        m = cands[0]
        return float(m.group(1)), m.group(0), False
    # 英文稿："Create a 30-second, 16:9 ..." 这种开头写法。只认靠前的数字，
    # 避免把正文里的 "hold for 2 seconds" 当成总时长。
    m = re.search(r"(\d+(?:\.\d+)?)\s*[- ]?\s*(?:second|sec)s?\b", text[:120], re.I)
    if m:
        return float(m.group(1)), m.group(0), False
    return None, None, False


def check_residue(text):
    out = []
    pairs = ((r"模板使用说明", FAIL, "模板使用说明未删"),
             (r"删除这句说明|删除本行|按本片需要填写|填完后删除", FAIL, "模板提示语未删"),
             (r"\[\[?[^\]\n]{1,24}\]\]?", FAIL, "方括号占位符残留"))
    for pat, level, msg in pairs:
        for m in re.finditer(pat, text):
            hit = m.group(0)
            inner = hit.strip("[]")
            # 时间戳、镜号、英文区间不算占位符
            if re.fullmatch(r"[\d:.\-–—~ ]+s?", inner) or re.fullmatch(r"[A-Za-z0-9 .\-_/]+", inner):
                continue
            # markdown 链接 [文字](地址) 不算占位符
            if text[m.end():m.end() + 1] == "(":
                continue
            # 不含中文的方括号视为英文机位/风格注释，例如 [Slow Orbital + Detail]
            if not re.search(r"[\u4e00-\u9fff]", inner):
                continue
            line = text[:m.start()].count("\n") + 1
            out.append((level, "残留", "%s（第 %d 行：%s）" % (msg, line, hit[:30])))
    if not any(r[1] == "残留" for r in out):
        out.append((PASS, "残留", "无模板说明、提示语与占位符"))
    return out


def check_timeline(text, duration, version=DEFAULT_VERSION):
    out = []
    ranges = extract_ranges(text)
    # 版本判定与连续性判定共用同一套解析结果，不另写正则，避免漏判
    if version == "2.0":
        return check_timeline_v20(text, ranges)
    if version == "2.5":
        out.append((PASS, "时间戳", "入口版本 2.5：整数秒时间戳可响应，按首尾相接核对"))
    if not ranges:
        out.append((WARN, "时间戳", "未发现时间戳；单镜连续描述可忽略，多段结构应补"))
        return out

    if len(ranges) == 1 and ranges[0][0] > 0.01:
        out.append((WARN, "时间戳", "只识别到一段 %s 且不从 0 开始，可能是时长描述，已忽略" % ranges[0][2]))
        return out

    total = len(ranges)
    maximal = [r for r in ranges
               if not any(o is not r and o[0] <= r[0] and r[1] <= o[1] and (o[1] - o[0]) > (r[1] - r[0])
                          for o in ranges)]
    nested = total - len(maximal)
    ranges = sorted(maximal, key=lambda r: r[0])
    if nested:
        out.append((PASS, "时间戳", "有 %d 段子时间线嵌套在镜头内，不参与首尾相接检查" % nested))
    if ranges[0][0] > 0.01:
        out.append((WARN, "时间戳", "首段从 %.1fs 开始，不是 0" % ranges[0][0]))

    big, small = [], []
    for prev, cur in zip(ranges, ranges[1:]):
        gap = cur[0] - prev[1]
        if gap > 1.0:
            big.append((prev, cur, gap))
        elif gap > 0.01:
            small.append((prev, cur))
        elif cur[0] < prev[1] - 0.01:
            out.append((WARN, "时间戳", "重叠：%s 与 %s" % (prev[2], cur[2])))
    for prev, cur, gap in big:
        out.append((FAIL, "时间戳", "断档 %.1fs：%s 之后接 %s" % (gap, prev[2], cur[2])))
    if small:
        sample = "、".join("%s→%s" % (p1[2], c1[2]) for p1, c1 in small[:2])
        out.append((WARN, "时间戳", "%d 处 1 秒内的缝隙（%s），按平台要求应首尾相接" % (len(small), sample)))

    end = max(r[1] for r in ranges)
    if duration is None:
        out.append((WARN, "时间戳", "结尾 %.1fs，但没找到声明时长" % end))
    elif abs(end - duration) > 0.5:
        out.append((FAIL, "时间戳", "结尾 %.1fs ≠ 声明 %.1fs，差 %.1fs" % (end, duration, end - duration)))
    else:
        out.append((PASS, "时间戳", "%d 段首尾相接，合计 %.1fs" % (len(ranges), end)))
    return out


def check_timeline_v20(text, ranges):
    """2.0 入口：按镜头顺序工作，不响应正文里的绝对秒数。
    正文出现绝对时间区间（0-3 秒 / 第 3 秒到第 7 秒 / 镜头1｜0-3 秒）判 FAIL。"""
    out = []
    if not ranges:
        out.append((PASS, "时间戳", "正文没有绝对时间区间，符合 2.0 按镜头顺序的写法"))
    else:
        for _, _, raw in ranges[:3]:
            out.append((FAIL, "时间戳",
                        "2.0 入口按镜头顺序工作、不响应绝对秒数：正文出现「%s」；"
                        "改成镜头顺序（镜头1／镜头2…），时长交给入口参数控制，正文里不要写绝对秒数" % raw))
        if len(ranges) > 3:
            out.append((FAIL, "时间戳",
                        "另有 %d 处绝对时间区间未列出（如「%s」）"
                        % (len(ranges) - 3, ranges[3][2])))
    # 单独的绝对秒点（不在区间里的），也给个提醒：先去掉已识别的区间原文
    rest = text
    for _, _, raw in ranges:
        rest = rest.replace(raw, " ")
    secs = [m.group(0) for m in re.finditer(
        r"第\s*\d+(?:\.\d+)?\s*秒|(?:在|于)\s*\d+(?:\.\d+)?\s*秒(?:处|时|后|内)|"
        r"\d+(?:\.\d+)?\s*秒(?:处|时)", rest)]
    if secs:
        out.append((WARN, "时间戳",
                    "%d 处单独的绝对秒点（如「%s」）；2.0 下正文只写镜头顺序，不写秒点"
                    % (len(secs), secs[0])))
    return out


def check_labels(text, images):
    out = []
    pat = re.compile(r"@\s*(图片|Image|视频|Video|音频|Audio)\s*(\d+)", re.I)
    buckets = {}
    for m in pat.finditer(text):
        buckets.setdefault(m.group(1).lower(), set()).add(int(m.group(2)))

    img = buckets.get("图片", set()) | buckets.get("image", set())
    if img:
        if min(img) < 1:
            out.append((FAIL, "素材标签", "编号从 0 开始：%s" % sorted(img)))
        if sorted(img) != list(range(1, max(img) + 1)):
            out.append((WARN, "素材标签", "编号不连续：%s" % sorted(img)))
        if images is not None and len(img) != images:
            out.append((FAIL, "素材标签", "标签 %d 个，实际上传 %d 张" % (len(img), images)))
        elif images is None:
            out.append((WARN, "素材标签", "图像标签 %d 个，未给 --images 无法核对数量" % len(img)))
        else:
            out.append((PASS, "素材标签", "图像标签 %d 个，与实际上传一致" % len(img)))
    else:
        out.append((PASS if images in (None, 0) else FAIL, "素材标签",
                    "没有图像标签" if images in (None, 0) else "声明了 %d 张参考图，但正文没有任何 @图片N" % images))

    bad = re.findall(r"@\s*(?:\d+|图\s*\d+)(?![\d])", text)
    if bad:
        out.append((WARN, "素材标签", "疑似无依据写法 %s，应为 @图片1 / @Image1" % "、".join(sorted(set(bad))[:3])))
    if re.search(r"分别(是|为)", text):
        out.append((FAIL, "素材指派", "出现\"分别是\"句式；官方点名会混淆角色，改成一素材一行"))
    return out


def check_dialogue(text):
    out = []
    long_lines = []
    for m in re.finditer(r"\{([^{}]{1,300})\}", text):
        s = m.group(1).strip()
        if len(s) > 30:
            long_lines.append((text[:m.start()].count("\n") + 1, len(s)))
    if long_lines:
        out.append((WARN, "台词", "%d 句超过 30 字（如第 %d 行 %d 字）；字幕与配音都容易出错，建议拆短"
                    % (len(long_lines), long_lines[0][0], long_lines[0][1])))
    else:
        out.append((PASS, "台词", "无超长台词" if "{" in text else "无台词块"))
    return out


# 字段名常见词，用来把【人物锁定】这类标题与【第一章：回家】这类画面字幕区分开
FIELD_WORDS = re.compile(
    r"^(?:人物|角色|主体|主角|配角|场景|环境|空间|地点|画面|构图|镜头|分镜|景别|机位|视角|"
    r"光线|光影|摄影|运镜|风格|画风|色调|制作|素材|参考|道具|服装|造型|妆发|妆容|表演|情绪|"
    r"表情|台词|对白|字幕|文字|声音|音效|音乐|配乐|节奏|剪辑|转场|开场|结尾|目标|卖点|品牌|"
    r"布局|交互|界面|步骤|阶段|材料|结果|时长|格式|规格|比例|画幅|约束|负向|说明|要求|故事|"
    r"叙事|动作|事件|规则|世界观|氛围|质感|特效|整体|视觉|生成|提示词|概述|概览|关键|细节|"
    r"补充|输出|内容|任务|需求|限制|参数|时间线|设定|首帧|尾帧|分镜脚本|镜头语言)")
# 章节号、带冒号的字标一律按画面字幕理解
SUB_MARK = re.compile(r"[：:]|^第[一二三四五六七八九十百零\d]+[章节幕集部篇段]")


def line_of(text, pos):
    return text[:pos].count("\n") + 1


def split_brackets(text):
    """把 【…】 区分为字段标题与画面字幕，返回 (headings, subtitles)，元素为 (行号, 内容)。

    判定顺序：带冒号或章节号的算字幕 → 命中字段词表的算标题 →
    整篇有 3 处以上独立 【】 的按外部模板的字段标题处理（单条字幕很少成组出现）→ 其余算字幕。
    """
    items = []
    for m in re.finditer(r"【([^】\n]{1,40})】", text):
        inner = m.group(1).strip()
        start = text.rfind("\n", 0, m.start()) + 1
        end = text.find("\n", m.end())
        if end == -1:
            end = len(text)
        line = text[start:end]
        standalone = re.fullmatch(r"\s*【[^】\n]{1,40}】\s*", line) is not None
        at_start = line.lstrip().startswith("【")
        items.append((line_of(text, m.start()), inner, standalone, at_start))

    n_standalone = sum(1 for it in items if it[2])
    n_at_start = sum(1 for it in items if it[3])
    headings, subtitles = [], []
    for ln, inner, standalone, at_start in items:
        if SUB_MARK.search(inner):
            subtitles.append((ln, inner))
        elif at_start and (FIELD_WORDS.match(inner) or n_at_start >= 2):
            headings.append((ln, inner))
        elif standalone and (FIELD_WORDS.match(inner) or n_standalone >= 3):
            headings.append((ln, inner))
        else:
            subtitles.append((ln, inner))
    return headings, subtitles


def check_headings(text):
    out = []
    headings, subtitles = split_brackets(text)
    if headings:
        out.append((WARN, "字段标题", "%d 处字段标题仍在用 【】：%s；它与画面字幕同符号，建议改 ▍字段"
                    % (len(headings), "、".join("第%d行「%s」" % h for h in headings[:3]))))
    else:
        out.append((PASS, "字段标题", "字段没用 【】 做标题" if "【" not in text else "【】 只出现在画面字幕里"))
    if subtitles:
        longest = max(subtitles, key=lambda x: len(x[1]))
        if len(longest[1]) > 20:
            out.append((WARN, "画面字幕", "%d 处画面字幕，最长 %d 字（第 %d 行「%s」）；句中越长越容易多字或错字，建议拆短或改成画面可读"
                        % (len(subtitles), len(longest[1]), longest[0], longest[1][:18])))
        else:
            out.append((PASS, "画面字幕", "%d 处画面字幕，最长 %d 字" % (len(subtitles), len(longest[1]))))
    else:
        out.append((PASS, "画面字幕", "无画面字幕"))
    lines = text.split("\n")
    field = re.compile(r"^\s*[^\s：:#\-*>|▍]{1,14}\s*[：:]\s*$")
    empty = []
    for i, line in enumerate(lines):
        if not field.match(line):
            continue
        nxt = next((l for l in lines[i + 1:] if l.strip()), None)
        if nxt is None or field.match(nxt):
            empty.append(i + 1)
    if empty:
        out.append((WARN, "空栏目", "第 %s 行只剩字段名" % "、".join(map(str, empty[:6]))))
    else:
        out.append((PASS, "空栏目", "无空字段"))
    return out


# 负向约束句的识别（中文交付稿为主，同时兼容英文稿的 no/avoid/without 写法）
NEG_LINE = re.compile(r"不要|禁止|避免|不得|不出现|无字幕|无 ?BGM|"
                       r"\b(?:no|without|avoid|never|do not|don't)\b", re.I)


def check_constraints(text):
    out = []
    lines = text.split("\n")
    idx = [i for i, l in enumerate(lines) if NEG_LINE.search(l)]
    if not idx:
        out.append((WARN, "负向约束", "没有找到负向约束句；确无需要可忽略"))
    else:
        ratio = (max(idx) + 1) / max(len(lines), 1)
        if ratio < 0.6:
            out.append((WARN, "负向约束", "约束句最早出现在 %.0f%% 处、最晚 %.0f%%，建议集中到结尾" % ((idx[0] + 1) * 100 / len(lines), ratio * 100)))
        else:
            out.append((PASS, "负向约束", "%d 处，集中在结尾" % len(idx)))
    return out


# —— 负向约束的质量：短、具体、成组放结尾；而且不能对模型下"数数"的指令 ——

# 条目级约束词：拆条目后用它切出"要禁止什么"
NEG_MARK = re.compile(r"不要|请不要|禁止|不得|避免|不出现|不加|别|无|不能|不应|不需要|"
                       r"\b(?:no|without|avoid|never|do not|don't)\b", re.I)
# 只剩字段名的行（标题行），比重复时不算证据
HEADING_LINE = re.compile(r"^\s*(?:[▍#]{1,6}\s*|【[^】\n]{1,24}】|[^：:\n]{0,12}[：:])\s*$")
# 正文里出现这些词，说明它自己已经在"管住"这件事，才算重复
NEG_CONTEXT = re.compile(r"不要|禁止|避免|不得|不|无|别|保持|一致|统一|固定|始终|全程|全片")
# 模型数不了的元指令：第 N 个镜头 / 不增加 / 不超过 N 个镜头 / 保持 N 段结构
# META_LINE 只收明确是指令的写法，用来认出"负向约束区"里这类行；
# 正文里的"第四个镜头里他抬头"是镜头指代，不算元指令，不能靠它划区。
META_LINE = re.compile(
    r"不(?:要|得|能|可以)?\s*(?:再|额外|擅自|随意)?\s*"
    r"(?:增加|添加|加入|多出|多拍|插入|添)[^。；\n]{0,8}(?:镜头|分镜)"
    r"|不(?:要|得|能|可以)?\s*(?:超过|超出|多于|大于|少于)\s*"
    r"[一二三四五六七八九十百零两\d]+\s*(?:个|段|条)?\s*(?:镜头|分镜)"
    r"|保持\s*[一二三四五六七八九十百零两\d]+\s*(?:段|个|条)\s*(?:结构|镜头|分镜|画面)"
    r"|(?:镜头|分镜)\s*(?:数量|个数|总数|数)\s*(?:不(?:要|得|能)?\s*)?"
    r"(?:超过|超出|多于|大于|少于|最多|至少|等于|为)\s*[一二三四五六七八九十百零两\d]"
    r"|(?:共|总共|全片|整片)?\s*[一二三四五六七八九十百零两\d]+\s*(?:个|段|条)\s*"
    r"(?:镜头|分镜)\s*[。．.！!？?]?\s*$")
# META_COUNT 在 META_LINE 之外，再收"第 N 个镜头""N 个镜头"这类写法（只在约束区里查）
META_COUNT = re.compile(
    META_LINE.pattern + "|"
    r"第\s*[一二三四五六七八九十百零两\d]+\s*(?:个|段|条|部)\s*(?:镜头|分镜|景|场景|画面|段落)"
    r"|[一二三四五六七八九十百零两\d]+\s*(?:个|段|条)\s*(?:镜头|分镜)")


def split_neg_items(line):
    """把一行拆成一条条负向约束条目：先按标点切，再按约束词切。
    约束词之前的标签（"约束："之类）会被丢掉，条目本身带约束词，方便直接展示。
    整段没有约束词、但本身是计数元指令的（"不增加第五个镜头"），整段算一条。"""
    out = []
    for seg in re.split(r"[，,；;、。\n]", line):
        seg = seg.strip()
        if not seg:
            continue
        marks = [m.start() for m in NEG_MARK.finditer(seg)]
        if not marks:
            if META_COUNT.search(seg):
                out.append(seg)
            continue
        for j, p in enumerate(marks):
            end = marks[j + 1] if j + 1 < len(marks) else len(seg)
            chunk = seg[p:end].strip(" 　:：-—、")
            if chunk:
                out.append(chunk)
    return out


def _is_constraint_line(line):
    """算不算负向约束行：约束句，或本身是计数元指令。"""
    return bool(NEG_LINE.search(line) or META_LINE.search(line))


def negative_block(text):
    """负向约束区：正文末尾成组的负向约束段。
    返回 (区内行号下标集合, [(行号, 条目), ...])。"""
    lines = text.split("\n")
    idx = [i for i, l in enumerate(lines) if _is_constraint_line(l)]
    if not idx:
        return set(), []
    keep = set()
    # 从最后一条约束句往前回溯，允许夹着标题行与空行；遇到正文就停
    for i in range(idx[-1], -1, -1):
        l = lines[i]
        if _is_constraint_line(l) or not l.strip() or HEADING_LINE.match(l):
            keep.add(i)
        else:
            break
    items = []
    for i in sorted(keep):
        for it in split_neg_items(lines[i]):
            items.append((i + 1, it))
    return keep, items


def neg_content(item):
    """条目里"要禁止什么"的部分：去掉约束词，只留中文。"""
    return "".join(re.findall(r"[一-鿿]", NEG_MARK.sub(" ", item)))


def _bigrams(s):
    """中文 2-gram 集合；中文分词不可靠，用字级重合做近似判定。"""
    s = "".join(re.findall(r"[一-鿿]", s))
    if len(s) < 2:
        return set()
    return {s[i:i + 2] for i in range(len(s) - 1)}


def check_neg_count(text):
    """对模型计数的元指令是无效输入：模型不会数镜头，
    "不增加第五个镜头"这类话要改成镜头顺序与镜头块本身。"""
    out = []
    _, items = negative_block(text)
    hits = []
    for ln, item in items:
        for m in META_COUNT.finditer(item):
            hits.append((ln, item, m.group(0)))
    if not hits:
        if items:
            out.append((PASS, "约束计数", "负向约束里没有让模型计数的元指令"))
        return out
    for ln, item, frag in hits[:3]:
        out.append((FAIL, "约束计数",
                    "负向约束里有「%s」这类计数元指令（第 %d 行「%s」）；模型不会数镜头，"
                    "请改用镜头顺序（镜头1／镜头2…）与镜头块本身来控制结构" % (frag, ln, item)))
    if len(hits) > 3:
        out.append((FAIL, "约束计数", "另有 %d 处计数元指令未列出" % (len(hits) - 3)))
    return out


def check_neg_items(text):
    """官方口径：负向约束要短。条目太多会跟场景描述抢注意力。"""
    out = []
    _, items = negative_block(text)
    if not items:
        return out
    if len(items) > 8:
        out.append((WARN, "约束条目",
                    "%d 条负向约束超过 8 条；官方口径是短、具体、成组放结尾，建议把同类项合成一条" % len(items)))
    else:
        out.append((PASS, "约束条目", "%d 条负向约束，在 8 条以内" % len(items)))
    return out


def check_neg_duplicate(text):
    """负向约束与正文说同一件事：同一件事说两遍会互相稀释注意力。"""
    out = []
    lines = text.split("\n")
    keep, items = negative_block(text)
    if not items:
        return out
    body = [(i + 1, l) for i, l in enumerate(lines)
            if i not in keep and l.strip() and not HEADING_LINE.match(l)]
    pairs = []
    for i, (ln, item) in enumerate(items):
        c = neg_content(item)
        if len(c) < 2:
            continue
        a = _bigrams(c)
        if not a:
            continue
        hit = None
        # 与后面的条目比（同一行里的两条也算重复）
        for j in range(i + 1, len(items)):
            ln2, item2 = items[j]
            c2 = neg_content(item2)
            if len(c2) < 2:
                continue
            b = _bigrams(c2)
            inter = a & b
            if inter and len(inter) / len(a) >= 0.8 and len(inter) / len(b) >= 0.8:
                hit = "约束第 %d 条（第 %d 行）「%s」" % (j + 1, ln2, item2)
                break
        if hit is None:
            for bln, l in body:
                b = _bigrams(l)
                inter = a & b
                if not inter or len(inter) / len(a) < 0.8:
                    continue
                if not NEG_CONTEXT.search(l):
                    continue      # 正文没在"管住"这件事，不算重复
                hit = "正文第 %d 行「%s」" % (bln, l.strip()[:18])
                break
        if hit:
            pairs.append("约束第 %d 条（第 %d 行）「%s」与%s重复" % (i + 1, ln, item, hit))
    if pairs:
        out.append((WARN, "约束重复",
                    "%d 处重复：%s；同一件事说一次就够" % (len(pairs), "；".join(pairs[:3]))))
    else:
        out.append((PASS, "约束重复", "负向约束没有和正文重复"))
    return out


NEG_RULES = (
    ("字幕", r"(?:不要|禁止|不出现|不加|避免|没有|无)\s*(?:任何)?\s*字幕",
     r"\b(?:no|without)\s+(?:subtitles?|captions?)\b"),
    ("台词", r"(?:不要|禁止|不出现|避免|没有|无)\s*(?:任何)?\s*(?:台词|对白|口白)",
     r"\b(?:no|without)\s+(?:dialogue|lines|speech)\b"),
    ("音乐", r"(?:不要|禁止|不出现|避免|没有|无)\s*(?:任何)?\s*(?:音乐|配乐|BGM|背景音乐)",
     r"\b(?:no|without)\s+(?:music|bgm|score|soundtrack)\b"),
)

MUSIC_CONTENT = re.compile(
    r"[（(][^）)\n]{0,24}(?:音乐|配乐|BGM|bgm|钢琴|旋律|鼓点|节拍)[^）)\n]{0,24}[）)]"
    r"|(?:背景音乐|配乐|BGM|bgm)\s*(?:响起|渐入|淡出|铺底|贯穿)")
DIALOGUE = re.compile(r"\{([^{}]{1,300})\}")


def check_conflict(text):
    """负向约束与正文内容对撞：写了"不要字幕"却仍有字幕，是交付事故，判 FAIL。"""
    out = []
    headings, subtitles = split_brackets(text)
    dialogues = [m.group(1).strip() for m in DIALOGUE.finditer(text) if m.group(1).strip()]
    music = MUSIC_CONTENT.findall(text)
    evidence = {
        "字幕": (subtitles, "画面字幕"),
        "台词": (dialogues, "台词块 {}"),
        "音乐": (music, "音乐描述"),
    }
    hits = []
    for name, cn, en in NEG_RULES:
        m = re.search(cn, text) or re.search(en, text, re.I)
        if not m:
            continue
        items, label = evidence[name]
        if not items:
            continue
        first = items[0]
        loc = ("第 %d 行「%s」" % (first[0], first[1][:16])) if isinstance(first, tuple) else "「%s」" % str(first)[:16]
        hits.append((FAIL, "约束冲突", "写了「%s」，正文却仍有 %d 处%s（%s）；两者只能留一个"
                     % (m.group(0).strip(), len(items), label, loc)))
    if hits:
        out.extend(hits)
    else:
        out.append((PASS, "约束冲突", "负向约束与正文内容不冲突"))
    return out


def check_limits(text, duration, images, version=DEFAULT_VERSION):
    """平台硬上限：按入口版本取数。

    2.0 与 2.5 的上限不同（2.0 单次 4–15 秒、9 图、3 视频、3 音频；
    2.5 单次 4–30 秒、30 图、10 视频、10 音频），混用会把平台会拒的稿子判成通过。
    不声明版本时按 2.5 的宽口径判定，但落在 2.0 更严的区间时提示一句。
    """
    out = []
    key = version if version in PLATFORM_LIMITS else DEFAULT_LIMITS
    lim = PLATFORM_LIMITS[key]
    strict = PLATFORM_LIMITS["2.0"] if key != "2.0" else None

    if duration is not None:
        if duration < 4:
            out.append((WARN, "平台上限", "声明 %.1f 秒低于单次最短 4 秒（Seedance 口径）；他入口按实际界面核对" % duration))
        elif duration > lim["dur_max"]:
            if key == "2.0":
                out.append((WARN, "平台上限", "声明 %.1f 秒超出 2.0 单次上限 %d 秒；2.0 没有长视频模式，需拆成多段生成"
                            % (duration, lim["dur_max"])))
            else:
                out.append((WARN, "平台上限", "声明 %.1f 秒超出单次 4–%d 秒；若用长视频模式（30–180 秒）或他入口可忽略"
                            % (duration, lim["dur_max"])))
        else:
            out.append((PASS, "平台上限", "时长 %.1f 秒在 %s 入口的 4–%d 秒区间内"
                        % (duration, key, lim["dur_max"])))
            if strict and duration > strict["dur_max"]:
                out.append((WARN, "平台上限", "但 2.0 入口单次只到 %d 秒；本稿按 %s 写，换 2.0 需分段"
                            % (strict["dur_max"], key)))

    if images is not None:
        if images > lim["images"]:
            out.append((FAIL, "平台上限", "参考图 %d 张超过 %s 入口上限 %d 张"
                        % (images, key, lim["images"])))
        elif images > lim["images_rec"]:
            out.append((WARN, "平台上限", "参考图 %d 张超出 %s 入口推荐 1–%d 张的稳定区间"
                        % (images, key, lim["images_rec"])))
        else:
            out.append((PASS, "平台上限", "参考图 %d 张在 %s 入口推荐区间内" % (images, key)))
        if strict and images > strict["images"]:
            out.append((WARN, "平台上限", "但 2.0 入口最多 %d 张参考图；本稿 %d 张在 2.0 会被拒"
                        % (strict["images"], images)))
    else:
        # 没给 --images 时，正文里的标签数就是至少要上传的图数——超上限照样是平台会拒
        img_pat = re.compile(r"@\s*(?:图片|Image)\s*(\d+)", re.I)
        tagged = {int(m.group(1)) for m in img_pat.finditer(text)}
        n = len(tagged)
        if n > lim["images"]:
            out.append((FAIL, "平台上限", "正文用了 %d 个图片标签，超过 %s 入口上限 %d 张"
                        % (n, key, lim["images"])))
        elif n > lim["images_rec"]:
            out.append((WARN, "平台上限", "正文用了 %d 个图片标签，超出 %s 入口推荐 1–%d 张的稳定区间"
                        % (n, key, lim["images_rec"])))
        if strict and n > strict["images"]:
            out.append((WARN, "平台上限", "但 2.0 入口最多 %d 张参考图；本稿 %d 张在 2.0 会被拒"
                        % (strict["images"], n)))

    pat = re.compile(r"@\s*(视频|Video|音频|Audio)\s*(\d+)", re.I)
    buckets = {}
    for m in pat.finditer(text):
        buckets.setdefault(m.group(1).lower(), set()).add(int(m.group(2)))
    vids = buckets.get("视频", set()) | buckets.get("video", set())
    auds = buckets.get("音频", set()) | buckets.get("audio", set())
    for label, s, cap in (("视频", vids, lim["videos"]), ("音频", auds, lim["audios"])):
        if len(s) > cap:
            out.append((FAIL, "平台上限", "%s素材 %d 段超过 %s 入口上限 %d 段"
                        % (label, len(s), key, cap)))
        if strict and len(s) > strict["videos" if label == "视频" else "audios"]:
            out.append((WARN, "平台上限", "但 2.0 入口%s素材只到 %d 段；换 2.0 需减量"
                        % (label, strict["videos" if label == "视频" else "audios"])))

    m = re.search(r"(\d{1,3})\s*(?:格|宫格|格栅)", text)
    if m and int(m.group(1)) > 15:
        out.append((WARN, "平台上限", "分镜栅格 %s 格，建议 <15 格（用线稿或火柴人）" % m.group(1)))
    return out


STATIC_WORDS = r"停住|停下|站定|愣住|凝住|对峙|保持.{0,6}(?:姿势|不动)|纹丝不动|站着不动|双方不动"
ACTION_VERBS = re.compile(r"打中|打空|出拳|踢|踹|摔|撞|抓|拽|推|拉|扑|翻滚|滚落|甩|抡|"
                          r"锁喉|膝顶|肘击|转身|侧身|后撤|倒地|滑出|滑坐|飞起|跃起|冲刺")


def check_action(text):
    out = []
    hits = [(text[:m.start()].count("\n") + 1, m.group(0)) for m in re.finditer(STATIC_WORDS, text)]
    if hits:
        out.append((WARN, "静态词", "%d 处：%s（节奏的顿宜改写成\"换一种运动\"）"
                    % (len(hits), "、".join("第%d行「%s」" % h for h in hits[:5]))))
    else:
        out.append((PASS, "静态词", "未出现停/愣/站定/对峙类写法"))

    n = len(ACTION_VERBS.findall(text))
    if n:
        out.append((PASS, "动作密度", "动作动词粗估 %d 个；这是下限参考，单元总数仍需按稿人工数" % n))
    else:
        out.append((WARN, "动作密度", "没数到动作动词，确认是否写成了动作提纲"))

    if re.search(r"(?:动作单元|单元总数|单元数|写作密度)[^\n。]{0,16}\d", text) or \
       re.search(r"\d{2,3}\s*个单元", text):
        out.append((PASS, "密度声明", "已写出单元总数或写作密度"))
    else:
        out.append((WARN, "密度声明", "没写动作单元总数或写作密度；动作类应先把总数定下来再写画面（见 pacing.md 第二节）"))
    return out


MOVES = re.compile(r"推进|推近|推轨|拉远|后拉|摇镜|横移|平移|环绕|跟拍|跟摇|升降|变焦|航拍|俯冲|甩镜")
CONNECT = re.compile(r"同时|一边|一面|以及|并|再加")


ASPECT = re.compile(r"\b(?:16:9|9:16|4:3|3:4|1:1|21:9|2\.35:1|2\.39:1)\b|竖屏|横屏|竖向|横向|方形画幅")


def check_format(text):
    if ASPECT.search(text):
        return [(PASS, "画幅", "已声明画幅或方向")]
    return [(WARN, "画幅", "没有写画幅（16:9 / 9:16 / 1:1 …）或方向；入口会按默认值出图")]


def check_camera(text):
    """一句里写两个主运镜，是画面崩掉的常见原因。"""
    hits = []
    for i, sent in enumerate(re.split(r"[。！？\n]", text), 1):
        moves = set(MOVES.findall(sent))
        if len(moves) >= 2 and CONNECT.search(sent):
            hits.append((i, "、".join(sorted(moves)), sent.strip()[:26]))
    if hits:
        i, mv, snip = hits[0]
        out = [(WARN, "运镜", "%d 处一句里出现两个主运镜（如「%s…」含 %s）；拆成相邻两拍" % (len(hits), snip, mv))]
    else:
        out = [(PASS, "运镜", "未发现一句多运镜")]
    return out


def check_beats(text):
    """生活/对白戏专用（--beats）：一拍塞太多动作会糊。
    产品片是静态质感、舞蹈是连续流动、动作片有密度指标，都不套这条。"""
    rows = []
    beats = []
    for line in text.split("\n"):
        m = re.search(r"(\d+(?:\.\d+)?)\s*[–—~-]\s*(\d+(?:\.\d+)?)\s*s", line)
        if not m:
            continue
        beats.append((float(m.group(1)), float(m.group(2)), line))
    last_end = max((b[1] for b in beats), default=None)
    for start, end, line in beats:
        span = end - start
        if end == last_end:          # 收尾本来就要求 ≥2.5 秒，必然是长拍，不查
            continue
        cjk = len(re.findall(r"[\u4e00-\u9fff]", line))
        if cjk < 12 or span <= 1.5:
            continue
        if re.search(r"[「“\"][^」”\"]{2,}[」”\"]", line):   # 对白为主的行不算压拍
            continue
        commas = line.count("，") + line.count("；")
        if commas >= 4:
            rows.append((start, span, commas))
    if rows:
        a, span, c = rows[0]
        return [(WARN, "节拍", "%d 拍跨度过大（如第 1 处 %.1fs 的拍里写了 %d 个分句）；生活戏按一拍一个可见变化、0.8–1.2 秒/拍拆开"
                 % (len(rows), span, c))]
    return [(PASS, "节拍", "时间块的行数与跨度匹配")]


def detect_rate(text):
    """从稿子里读语速区间（音拍/秒），返回 (慢, 快)；读不到默认 (5,5)。"""
    vals = []
    for m in re.finditer(r"(\d+(?:\.\d+)?)\s*(?:[-–~]\s*(\d+(?:\.\d+)?)\s*)?音拍", text):
        vals.append(float(m.group(1)))
        if m.group(2):
            vals.append(float(m.group(2)))
    if not vals:
        return 5.0, 5.0
    return max(3.5, min(vals)), min(8.0, max(vals))


def check_dialogue_fit(text):
    """台词字数 ÷ 语速 ≈ 需要秒数，和这一段跨度比。
    只有"按最快语速也念不完"才告警；按慢速念不完的记为偏紧，不阻断。"""
    slow, fast = detect_rate(text)
    over, tight = [], []
    for line in text.split("\n"):
        m = re.match(r"\s*((?:\d{1,2}:)?\d{1,2}(?::\d{2})?(?:\.\d{1,2})?)\s*[–—~-]\s*"
                     r"((?:\d{1,2}:)?\d{1,2}(?::\d{2})?(?:\.\d{1,2})?)(?=\s|$)", line)
        if not m:
            continue
        try:
            span = _to_sec(m.group(2)) - _to_sec(m.group(1))
        except ValueError:
            continue
        quotes = re.findall(r"[「“\"]([^」”\"]{1,200})[」”\"]", line)
        if not quotes or span <= 0:
            continue
        speech = "".join(quotes)
        chars = len(re.findall(r"[\u4e00-\u9fff]", speech))   # 只按中文计音拍，英文稿跳过
        if chars < 4:
            continue
        pauses = speech.count("，") * 0.15 + speech.count("、") * 0.1 + speech.count("。") * 0.25 \
            + speech.count("？") * 0.25 + speech.count("！") * 0.25
        need_fast = chars / fast + pauses
        need_slow = chars / slow + pauses
        if need_fast > span + 0.3:
            over.append((chars, need_fast, span))
        elif need_slow > span + 0.3:
            tight.append((chars, need_slow, span))

    if over:
        c, need, span = max(over, key=lambda r: r[1] - r[2])
        return [(WARN, "台词时长", "%d 处念不完：最长一句 %d 字即便按 %.1f 音拍/秒也要 %.1f 秒，这一段只有 %.1f 秒；删字或加时"
                 % (len(over), c, fast, need, span))]
    if tight:
        c, need, span = max(tight, key=lambda r: r[1] - r[2])
        return [(PASS, "台词时长", "%d 处偏紧（最长 %d 字按 %.1f 音拍/秒需 %.1f 秒，这段 %.1f 秒），按快速念能过"
                 % (len(tight), c, slow, need, span))]
    return [(PASS, "台词时长", "台词都能在段内念完（语速 %.1f–%.1f 音拍/秒）" % (slow, fast))]


def check_shots(text):
    """多镜/多人稿要求先有镜头表：含机位与末帧的表头。只查有没有，不查填得对不对。"""
    rows = [l for l in text.split("\n") if l.strip().startswith("|")]
    if any(("机位" in r or "机位侧" in r) and ("末帧" in r or "结束" in r) for r in rows):
        return [(PASS, "镜头表", "有含机位与末帧的镜头表")]
    return [(WARN, "镜头表", "多镜稿却没排镜头表（机位／入画／视线／一个动作／其他人／光／末帧）；空格会由模型用默认值填，见 references/shot-table.md")]


def lint(text, duration=None, images=None, action=False, beats=False, shots=False, version=DEFAULT_VERSION):
    declared, raw, explicit = declared_duration(text)
    if duration is None:
        duration = declared
        # 没有明确标注时长时，以时间线末端为准——避免"20.7 秒起他退向…"这类叙述被当成总时长
        rng = extract_ranges(text)
        if rng and declared is None:
            duration = max(r[1] for r in rng)
            raw = "由时间线推断"
    results = []
    results += check_residue(text)
    results += check_timeline(text, duration, version)
    results += check_labels(text, images)
    results += check_headings(text)
    results += check_dialogue(text)
    results += check_constraints(text)
    results += check_neg_count(text)
    results += check_neg_items(text)
    results += check_neg_duplicate(text)
    results += check_conflict(text)
    results += check_limits(text, duration, images, version)
    results += check_format(text)
    results += check_dialogue_fit(text)
    if beats:
        results += check_beats(text)
    if shots:
        results += check_shots(text)
    results += check_camera(text)
    if action:
        results += check_action(text)
    return results, duration, raw


def report(name, results, declared, raw, duration, images, action, beats=False, shots=False,
           version=DEFAULT_VERSION):
    print("=" * 66)
    print("文件：%s" % name)
    head = "声明时长：%s   参考图：%s   模式：%s" \
        % ("%g 秒（%s）" % (duration, raw) if duration else "未识别",
           "未给" if images is None else "%d 张" % images,
           ("动作片" if action else "生活戏（查节拍）" if beats else "普通"))
    if version != "unknown":
        head += "   版本：%s" % version
    print(head)
    print("=" * 66)
    for level, cat, msg in results:
        print("[%-4s] %s：%s" % (level, cat, msg))
    fails = sum(1 for r in results if r[0] == FAIL)
    warns = sum(1 for r in results if r[0] == WARN)
    print("-" * 66)
    if fails:
        print("FAIL %d / WARN %d —— 先改 FAIL，再决定 WARN 里哪些是真问题。" % (fails, warns))
    else:
        print("FAIL 0 / WARN %d —— 形式检查通过；画面是否成立仍要看稿和看片。" % warns)
    print("边界：本脚本只查形式，不判断好不好看、打得对不对、身份会不会漂。")
    return 1 if fails else 0


BAD = """生成一条[总时长]秒、[画幅]的动作视频，时长 12 秒。
@图片1 是男主，@图片2 是女主，@图3 是场景，两张图分别是男主和女主。
【动作链】他抱住鱼站在原地对峙，画面极短地凝住。
[00:00-00:03] 交手。
[00:05-00:08] 他愣了。
不要字幕。
"""

# 正例按默认版本（2.0）写：镜头顺序，不出现绝对秒数
GOOD = """▍格式
12 秒，16:9，三个相连镜头。
▍主体
@图片1 定义男主外观；@图片2 定义女主外观。成片中始终只有这两个人。
▍镜头
镜头1：他侧身让过，脚在地砖上滑出半步。
镜头2：对手一拳砸在卷闸上，卷闸凹进去一块。
镜头3：他抓住对手衣领往侧面拽，两人一起撞进积水里。
▍动作密度
动作单元 28 个，写作密度 2.3 单元/秒。
▍约束
保持两人面部结构与服装一致。不要字幕，不要 BGM。
"""

# 同一支片的 2.5 写法：连续整数秒时间轴。只在 --version 2.5 下算正例
GOOD_25 = """▍格式
12 秒，16:9，三个相连镜头。
▍主体
@图片1 定义男主外观；@图片2 定义女主外观。成片中始终只有这两个人。
▍时间
[00:00-00:04] 他侧身让过，脚在地砖上滑出半步。
[00:04-00:08] 对手一拳砸在卷闸上，卷闸凹进去一块。
[00:08-00:12] 他抓住对手衣领往侧面拽，两人一起撞进积水里。
▍动作密度
动作单元 28 个，写作密度 2.3 单元/秒。
▍约束
保持两人面部结构与服装一致。不要字幕，不要 BGM。
"""

CONFLICT = """总时长 12 秒，9:16 竖屏。
▍镜头
镜头1：她拎着袋子进门。
镜头2：她蹲下捡菜。
镜头3：她走向客厅。
▍字幕
【第一章：回家】
▍台词
{我回来了。}
▍约束
不要字幕，不要台词，不要 BGM。
"""


FIX_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")


def fixture(name):
    """读回归样本；样本不在就返回 None，脚本单独拷走也能用。"""
    path = os.path.join(FIX_DIR, name)
    if not os.path.isfile(path):
        return None
    return read(path)


def selftest():
    ok = True
    bad, _, _ = lint(BAD, images=2, action=True)
    good, _, _ = lint(GOOD, images=2, action=True)
    good25, _, _ = lint(GOOD_25, images=2, version="2.5")
    bad_f = [r for r in bad if r[0] == FAIL]
    good_f = [r for r in good if r[0] == FAIL]
    good25_f = [r for r in good25 if r[0] == FAIL]
    if good25_f:
        print("[失败] 2.5 写法正例报出 FAIL：%s" % good25_f); ok = False
    cats = {r[1] for r in bad_f}
    for need in ("残留", "时间戳", "素材指派"):
        if need not in cats:
            print("[失败] 反例没报出 %s" % need); ok = False
    if good_f:
        print("[失败] 正例报出 FAIL：%s" % good_f); ok = False
    # 约束冲突：写"不要字幕/不要台词"却留着字幕与台词
    conf, _, _ = lint(CONFLICT)
    conf_f = [r for r in conf if r[0] == FAIL]
    if {r[1] for r in conf_f} != {"约束冲突"} or len(conf_f) != 2:
        print("[失败] 约束冲突应报 2 条 FAIL，实际：%s" % conf_f); ok = False
    # 合法画面字幕不能被当成字段标题
    warn_cats = {r[1] for r in lint("【第一章：回家】\n{你好。}\n")[0] if r[0] == WARN}
    if "字段标题" in warn_cats:
        print("[失败] 合法画面字幕仍被当成字段标题"); ok = False

    # ---- 入口版本：默认 2.0（拦绝对时间区间），显式 --version 2.5 才放宽 ----
    v20 = fixture("version-2.0-timestamps.txt")
    if v20:
        res20, _, _ = lint(v20, version="2.0")
        if not any(r[0] == FAIL and r[1] == "时间戳" for r in res20):
            print("[失败] 2.0 入口没拦下正文里的绝对时间区间"); ok = False
        res25, _, _ = lint(v20, version="2.5")
        if any(r[0] == FAIL and r[1] == "时间戳" for r in res25):
            print("[失败] 2.5 入口不该按 2.0 的口径判 FAIL"); ok = False
        res_un, _, _ = lint(v20)
        if not any(r[0] == FAIL and r[1] == "时间戳" for r in res_un):
            print("[失败] 不声明版本时没按默认的 2.0 口径判 FAIL"); ok = False

    # ---- 平台上限按版本取数：2.0 比 2.5 严，不能混用 ----
    over = "生成一条 20 秒、16:9 的短片。\n@图片1 定义主角。\n"
    res_20, _, _ = lint(over, images=12, version="2.0")
    if not any(r[0] == FAIL and r[1] == "平台上限" and "9 张" in r[2] for r in res_20):
        print("[失败] 2.0 入口没拦下超过 9 张参考图"); ok = False
    res_25, _, _ = lint(over, images=12, version="2.5")
    if any(r[0] == FAIL and r[1] == "平台上限" for r in res_25):
        print("[失败] 2.5 入口不该按 2.0 的素材上限判 FAIL：%s"
              % [r[2] for r in res_25 if r[0] == FAIL]); ok = False
    if not any(r[0] == WARN and r[1] == "平台上限" and "2.0" in r[2] for r in res_25):
        print("[失败] 2.5 入口用了 2.0 会拒的素材数时没有提示"); ok = False
    res_20b, _, _ = lint(over, images=12, version="2.0")
    if not any(r[0] == WARN and r[1] == "平台上限" and "15 秒" in r[2] for r in res_20b):
        print("[失败] 2.0 入口的 15 秒上限没提示"); ok = False

    # ---- 没给 --images 时，正文里的标签数就是至少要上传的图数 ----
    lim = fixture("version-2.0-limits.txt")
    if lim:
        r20, _, _ = lint(lim, version="2.0")
        if not any(r[0] == FAIL and r[1] == "平台上限" and "12 个图片标签" in r[2] for r in r20):
            print("[失败] 2.0 入口没从正文标签数判出超过 9 张"); ok = False
        r25, _, _ = lint(lim, version="2.5")
        if any(r[0] == FAIL and r[1] == "平台上限" for r in r25):
            print("[失败] 2.5 入口不该按 2.0 的图片上限判 FAIL"); ok = False

    # ---- 负向约束的质量：元指令 FAIL，条目过多与重复 WARN ----
    meta = fixture("neg-meta-count.txt")
    if meta:
        res, _, _ = lint(meta)
        if not any(r[0] == FAIL and r[1] == "约束计数" for r in res):
            print("[失败] 负向约束里的计数元指令没报 FAIL"); ok = False
    many = fixture("neg-too-many.txt")
    if many:
        res, _, _ = lint(many)
        if not any(r[0] == WARN and r[1] == "约束条目" for r in res):
            print("[失败] 负向约束条目过多没告警"); ok = False
    dup = fixture("neg-duplicate.txt")
    if dup:
        res, _, _ = lint(dup)
        if not any(r[0] == WARN and r[1] == "约束重复" for r in res):
            print("[失败] 负向约束与正文重复没告警"); ok = False

    if ok:
        print("[通过] 反例命中 %d 个 FAIL（%s）；正例 0 FAIL" % (len(bad_f), "、".join(sorted(cats))))
        print("[通过] 约束冲突报 2 条；字段标题与画面字幕已区分")
        print("[通过] 默认按 2.0 拦绝对时间区间；显式 --version 2.5 才放宽")
        print("[通过] 平台上限按版本取数：2.0 拦 9 张与 15 秒，2.5 按 30 张与 30 秒判")
        print("[通过] 负向约束：元指令判 FAIL、条目过多与重复判 WARN")
        print("[提示] 正例剩余 WARN：%s" % ([r[2] for r in good if r[0] == WARN] or "无"))
    return 0 if ok else 1


def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        return 2
    if "--help" in args or "-h" in args:
        print(__doc__)
        return 0
    if "--selftest" in args:
        return selftest()

    path, duration, images, action, beats, shots = None, None, None, False, False, False
    version = DEFAULT_VERSION
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--duration" and i + 1 < len(args):
            duration = float(args[i + 1]); i += 2; continue
        if a == "--images" and i + 1 < len(args):
            images = int(args[i + 1]); i += 2; continue
        if a == "--version" and i + 1 < len(args):
            v = args[i + 1]
            if v not in VERSIONS:
                print("--version 只能取：%s" % "、".join(VERSIONS))
                return 2
            version = v; i += 2; continue
        if a == "--action":
            action = True; i += 1; continue
        if a == "--beats":
            beats = True; i += 1; continue
        if a == "--shots":
            shots = True; i += 1; continue
        if a.startswith("-"):
            print("未知参数：%s" % a); print(__doc__); return 2
        path = a; i += 1

    if not path or not os.path.isfile(path):
        print("找不到文件：%s" % path)
        return 2

    text = read(path)
    results, eff_duration, raw = lint(text, duration, images, action, beats, shots, version)
    return report(os.path.basename(path), results, eff_duration, raw, eff_duration, images, action,
                  beats, shots, version)


if __name__ == "__main__":
    sys.exit(main())
