"""AI 味与复读统计:密度指标、句式模式、跨章复读率、口头禅镜像、黑名单绕行。纯统计,零模型。

用法:
  python style_stats.py <项目目录> [--chapter N] [--all] [--window 5] [--threshold X]

默认体检"最新一章"(有未回写章则优先),并附全书口头禅 top 榜。
指标含义与警戒线见 references/ai-taste.md;投稿前文字/排版硬伤见 references/webnovel-polish.md。
本脚本只报数,判定(修/不修)由作者与审校做 —— 尤其"排版自查"五项只给信号,
系统面板/弹幕/口号/念信等例外场景由人工放行。

**本脚本只看最新章(保证章节循环快)**;要全书普查请用 taste_audit.py。
复读率用"本书自身基线 ×1.8"相对判定 —— 绝对阈值(如 0.30)对中文长篇不可达。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

from _common import (CONNECTOR, CONNECTOR_LIMIT, DIALOG_EXPLAIN, DIALOG_EXPLAIN_LIMIT,
                     EMO_SUMMARY, EMO_SUMMARY_LIMIT, PACER, PACER_LIMIT, PACER_PHRASE,
                     PACER_PHRASE_LIMIT, THEME_SUMMARY, THEME_SUMMARY_LIMIT,
                     blacklist_variants, ch_path, count_words, force_utf8_stdio,
                     load_blacklist, load_json, proper_nouns, quota_proxies, read_text)

SIMILE = re.compile(r"像|如同|仿佛|宛如|好似|犹如|恰似")
PILED = re.compile(r"(?:[\u4e00-\u9fff]{1,4}的){3,}[\u4e00-\u9fff]")
NOTBUT = re.compile(r"不是[^。！？!?]{1,15}[，,]而是")
DIALOG = re.compile(r"[“「\"『]")
CJK = re.compile(r"[\u4e00-\u9fff]+")
PUNCT = re.compile(r"[“”\"'「」『』《》——……·、,，。.!！?？;：:;()\[\]()\n\r\t ]")
SIMILE_LIMIT = 2.5     # 次/千字
EXCL_LIMIT = 6.0       # 个/千字
PILED_LIMIT = 2        # 全章处数
NOTBUT_LIMIT = 2       # 全章处数
DIALOG_GAP_LIMIT = 2500  # 字
START_RUN_LIMIT = 4    # 连续同开头段落数
# 跨章复读:绝对阈值对中文长篇不可达(实测本书峰值仅 12%),改为相对自身基线。
# 基线 = 全部分章两两 3-gram 包含率的中位数;超过 基线×REPEAT_FACTOR 才报警。
REPEAT_FACTOR = 1.8
REPEAT_FLOOR = 0.15    # 基线乘数低于此值时用它托底,防止低自相似的书被误报

# ---- 句长节奏(叙述句):AI 的句子长度向均值聚集,真人长短交错 ----
SENT_SPLIT = re.compile(r"[。！？!?…]+|(?:\r?\n)+")
DIALOG_SEG = re.compile(r"[“「『][^”」』]*[”」』]")
TITLE_LINE = re.compile(r"^#.*$", re.M)
SHORT_SENT = 12        # 短句阈值(字)
LONG_SENT = 60         # 单句上限(字):超了读起来要断气
COMMA_RUN = 7          # 单句逗号数上限:一逗到底
STD_MIN = 8.0          # 句长标准差下限:低于此值 = 句长均匀
SHORT_RATIO_MIN = 0.15

# ---- 段落级碎句堆叠(局部节奏病,全章指标看不到)----
# 全章级"短句占比<15%"只能抓"太均匀",抓不到"普通叙述里连续 5-6 句碎句";
# 但短句堆叠在高强度动作段是合法武器(刀落。他偏头。瓦裂。),所以按段落判:
# 段内连续短句多、且动作词密度低 → 碎句堆叠;动作词密集 → 只提示"注意单调性"。
# 启发式,只提示交人工复核,不自动改写。
SHORT_RATIO_HINT = 0.75   # 段内短句占比达到此值
SHORT_RUN_MIN = 5         # 段内连续短句数下限
PARA_SENT_MIN = 5         # 段内叙述句数下限(对白段与 1-2 句短段落不参与)
NARR_CHAR_MIN = 20        # 段内剥离对白后的叙述字数下限(纯对白段不参与;5 句以上
                          # 的短碎句段可能只有 20 字左右,下限别设太高,防漏报)
ACTION_LEX = re.compile(
    r"砍|劈|刺|格|挡|闪|避|跃|扑|冲|撞|踢|拳|掌|剑|刀|枪|弓|弩|盾|甲|"
    r"跌|摔|滚|爬|退|转|跳|抓|掀|砸|崩|裂|血|伤|痛|喘|汗|溅|倒|扑通|哗啦")

# ---- 反方向:短句过密 / 功能短句连排(人为强调感) ----
# 校准(2026-10-10,实书 28+1 章):成稿叙述短句占比 12%-40%(中位 18%),段落级碎句零命中;
# 合成碎句/鼓点样本 60%-100%。因此高占比只在"动作/紧张密度低"时才提示;
# 打斗/追逐/惊恐场景一律豁免(紧张词密度判场景)。
SHORT_RATIO_MAX = 0.65      # 全章短句占比上限(高于此值且非紧张场景才提示)
TENSION_DENSITY_MIN = 10.0  # 动作+紧张词密度(次/千字):达到视为打斗/追逐/惊恐场景
EA_RUN_MIN = 3              # 功能连排:连续短句数下限(低于 SHORT_RUN_MIN,专抓鼓点强调)
EA_CHAR_MIN = 12            # 功能连排的段落字数下限:4 句鼓点段常只有 15-19 字,
                            # 比碎句堆叠的 NARR_CHAR_MIN 低,否则真鼓点会漏
# 紧张/追逐/惊恐词(打斗外的第二类"短句合法"场景;只用于豁免与分类,不参与定罪)
TENSION_LEX = re.compile(
    r"追|逃|窜|躲|奔|跑|抢|翻|跨|截|拦|围|逼|甩|扯|拽|踹|"
    r"惊|骇|恐|惧|慌|颤|抖|嘶|吼|喊|叫|哭|僵|缩|屏|呛|砰|轰|哗|啪|嗵|咚|塌")
# 短句功能分类(用于"动作-感受-判断-总结"连排检测,人为强调感的主要来源)
FEEL_LEX = re.compile(r"疼|痛|冷|热|烫|累|酸|麻|慌|怒|急|闷|堵|怕|沉|空|软|倦|渴|饿|哽|涩")
JUDGE_LEX = re.compile(r"明白|懂了|知道|意识到|想通|看清|认出|察觉|猜到|发现|确定|清楚|醒悟")
SUMM_LEX = re.compile(r"终于|从此|再也|注定|一切|所有|全都|永远|结束|回不去|原来|这就是|没有了|完了|晚了")

# ---- 段落节奏:一句一段(句级指标看不见的排版级 AI 味)----
# 病根:逐句生成时"每句独立成行"是局部最安全的选择 —— 不会写出病句,看着也像网文。
# 代价是每个句子权重相同、强调失效,读者被强制高频停顿。真人按"意群"分段:
# 一个动作+一个反应+一句判断挤在同一段,落锤句才单独成段。
# 校准(本书 1-5 章 + 同作者润色稿,2026-10-19):
#   正常稿  段密度 26.5-37.2/千字,单句段 44%-65%,最长连续 4-9 段
#   病稿    段密度 43.2/千字,单句段 80%,最长连续 16 段
# **单句段占比不可单独定罪**:第 2 章 65%、润色稿 44% 都合法(对白密集章天然偏高)。
# 有区分度的是"段密度"与"最长连续串" —— 后者专抓"整片场景被拆成一行一句"。
ONE_SENT_RUN_MAX = 10      # 连续单句段上限
PARA_DENSITY_MAX = 40.0    # 段密度上限(段/千字):碎成一行一段时显著偏高
PARA_DENSITY_WARN = 36.0   # 段密度提示线(留缓冲,避免对白密集章误报)

# ---- 连续说明文段:叙述者中断场景、连着讲背景/原理(百科说教的主要形态)----
# 判据三段:①剥离对白后 ≥12 字;②没有"镜头能看见的物理动作";③含术语/制度词,
# 或有 ≥2 个解释连接词。连续 ≥2 段即提示 —— 单段说明合法(一句带过),连排才是病。
EXPO_MIN_CHARS = 12
EXPO_TERM = re.compile(
    r"细胞|分子|离子|黏膜|神经|物理|化学|杂质|氯化|结晶|挥发|酸气|受体|含量|浓度|"
    r"提纯|纯度|血红|蛋白|免疫|热力学|压强|密度|频率|氧化|还原|催化|"
    r"官盐|粗盐|精盐|雪盐|溶解|过滤|重结晶|"
    r"刑统|县衙|生员|御史|朝廷|礼房|勾牒|军械|律例|律法|品级|俸禄")
EXPO_CONN = re.compile(
    r"因为|所以|这是|那是|原来|正因|毕竟|只要|意味着|能够|属于|称为|不过是|"
    r"正是因为|也就是说|换句话说|本质上|由此|可见|凡是|一律|按律|依律")
# 只收"身体能做出的动作"。看/听/说/问/答/查/见 不算 —— 说明文里到处都是"看""说"。
EXPO_ACTION = re.compile(
    r"走|跑|站|坐|躺|趴|蹲|跪|拿|放|推|拉|抱|按|抓|掀|砸|扔|塞|浇|烧|煮|挖|搬|端|递|接|"
    r"穿|脱|洗|擦|敲|踩|跨|扶|挥|甩|踢|砍|劈|刺|挡|闪|避|跃|扑|冲|撞|抖|缩|退|转|抬|低|"
    r"伸|握|咳|笑|哭|喊|吼|叫|瞪|盯|瞧|瞥|摸|碰|停|跺|迈|挪|靠|倚|拽|扯|拖|咬|吐|吞|咽")

# ---- 标点习惯:AI 爱用省略号留白、破折号解释;机械错误一律拦 ----
PUNCT_REPEAT = re.compile(r"([！？。，、；!?])\1+")
HALFWIDTH_CJK = re.compile(r"[\u4e00-\u9fff][,.!?;:][\u4e00-\u9fff]")
DASH_LIMIT = 3.0       # 破折号,次/千字
ELLIPSIS_LIMIT = 3.0   # 省略号,次/千字

# ---- 投稿前文字与排版自查(网文平台硬约束;详见 webnovel-polish.md)----
# 这些只报信号,不判罪:系统面板/弹幕/口号/念信/书信等是题材刚需,人工按例外放行。
# "抽象形容叠用":无边/极致/深入骨髓 三段同类短语用顿号连发 —— 读者想不出画面。
PILED_STACK = re.compile(
    r"(?:[\u4e00-\u9fff]{1,5}的[^，。！？、;；]{1,8}[、,]){2,}"
    r"[\u4e00-\u9fff]{1,5}的[^，。！？、;；]{1,8}")
DECOR_SYM = re.compile(r"[△★☆♥♛√✦✧◆◈※]")   # 当装饰用的非常规符号
SPEC_LINE = re.compile(r"^[^：:。！？]{1,12}[：:]\s*[^。！？]{1,24}$")  # "字段:数值"参数行
CH_BREAK = re.compile(r"[，,、；;：:]$")        # 章末停在句中标点 = 疑似强行分章
DIALOG_OPEN = "“「\"『"
DIALOG_CLOSE = "”」\"』"
SPEECH_TAG = re.compile(r"(?:说道|说|道|问|答|喊|叫|低声|沉声|冷声|笑道|回道|开口)$")
TAG_PUNCT = re.compile(r"[：:，,。！？!?；;、\s…—-]")
DECOR_LIMIT = 2        # 装饰符号,处/章(零星一两处不算大面积,三处起报)
SPEC_RUN_MIN = 3       # 参数清单,连续行数
BARE_DLG_RUN_MIN = 4   # 短对话连排,连续纯对白段数

# ---- 真人参考区间(只对照不判罪)----
# 来源:oh-story-claudecode v0.10.0 的预注册对照实测 —— 七猫三本完结书(玄幻/古言/现言)
# 前 30 章的"真人"读数:短段(≤20字)占比 ≈19%、叙述句长中位数 ≈38.9 字、
# 省略号 ≈1.1 次/千字(对话 0.83、叙述 0.27)。同一测试里,含"奖励短句"技法的
# skill 组短段占比 45-59%、句长中位数 17-21 字 —— 比"没上 skill"的底座(42%)更碎。
# 教训(v3.13 收录):**任何"奖励短句/单句成段"的写法指导都可能把产出推向电报体**;
# 这三个数字只作对照锚点 —— 单章偏离不是罪(题材/场景差异大),连续整书偏离才交人工复核。
HUMAN_REF_SHORT_PARA = 0.19    # 短段(≤20字)占比
HUMAN_REF_SENT_MEDIAN = 38.9   # 叙述句长中位数(字)
HUMAN_REF_ELLIPSIS = 1.1       # 省略号 次/千字
HUMAN_REF_SOURCE = "真人参考"   # 区间来源标签(报告行前缀);被项目级覆盖时换成"本书语料基线"
SHORT_PARA_CHARS = 20          # "短段"边界(字)


def load_human_ref_override(project: Path) -> str | None:
    """style/human-ref.json 覆盖内置真人参考区间(corpus_stats.py --write-ref 生成)。

    用途:用户拿自己的对标书/旧作语料跑过 corpus_stats 后,把"专属真人锚点"
    替换内置的通用锚点 —— 报告行从「真人参考 ≈38.9 字」变为「本书语料基线 ≈33.5 字」。
    值域护栏:荒谬值(中位 5-120 字之外等)拒绝并警告,防坏基线污染报告。
    返回来源标签;无覆盖返回 None(一切如 v3.13)。
    """
    global HUMAN_REF_SHORT_PARA, HUMAN_REF_SENT_MEDIAN, HUMAN_REF_ELLIPSIS, HUMAN_REF_SOURCE
    p = Path(project) / "style" / "human-ref.json"
    if not p.exists():
        return None
    try:
        d = load_json(p)
    except Exception:
        return None
    med, sp, el = d.get("sent_median"), d.get("short_para"), d.get("ellipsis")
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (med, sp, el)):
        return None
    if not (5 <= med <= 120 and 0 <= sp <= 1 and 0 <= el <= 20):
        print("[Warn] style/human-ref.json 数值超出护栏(中位 5-120 字 / 占比 0-1 / 省略号 0-20/千),"
              "已忽略 —— 重跑 corpus_stats --write-ref 生成。", file=sys.stderr)
        return None
    HUMAN_REF_SENT_MEDIAN = float(med)
    HUMAN_REF_SHORT_PARA = float(sp)
    HUMAN_REF_ELLIPSIS = float(el)
    HUMAN_REF_SOURCE = "本书语料基线"   # 短标签进报告行;json 里的 source 字段留完整出处
    return HUMAN_REF_SOURCE

# ---- 感官通道(启发式词表,只报数):AI 只写"看见",真人写气味/声音/触感/冷热疼痒 ----
SENSES = {
    "视觉": re.compile(r"看|瞧|盯|瞥|瞄|目光|视线|眼神|颜色|光亮|发亮|昏暗|阴影"),
    "听觉": re.compile(r"听|声响|声音|响声|喊|嚷|吼|嗡|轰|哗啦|叮当|咕嘟|安静|沉默|嗓"),
    "嗅觉": re.compile(r"闻|气味|香味|香气|腥|烟味|糊味|臭"),
    "味觉": re.compile(r"尝|甜|苦|咸|酸|涩|辣|味道|舌尖"),
    "体感": re.compile(r"冷|热|烫|凉|冰|疼|痛|麻|痒|湿|潮|硬|粗糙|黏|硌|寒|暖|闷"),
}
NONVISUAL_MIN = 1.0    # 非视觉感官密度下限,次/千字

# ---- 叙述层黑话/书面词(folk-speech 词汇上限:叙述不得越过视角角色的眼睛) ----
# 只扫剥离对白后的叙述文本 —— 专业词在"懂它的人"嘴里合法,从叙述层冒出来才是作者越权
NARR_BUZZ = re.compile(
    r"赔付|机制|优化|绩效|指标|闭环|赋能|抓手|系统性|结构性|标准化|规范化|"
    r"底层逻辑|颗粒度|结构性|流程化|体系化|维度|层逻辑|整体而言|综合来看")
BUZZ_LIMIT = 1.0   # 次/千字:真人在叙述里几乎不用,超 1 次/千字即逐条问"这个角色说得出吗"

# ---- 术语腔检测(真实书稿开篇实测沉淀:检测层全绿、读者仍觉“不够通俗”的标本) ----
# ① 科技术语密度:科学词从叙述层冒出来。注意"脑内层"(角色的念头)里的术语是合法方言,
#    但正则分不出脑内/摄像机 —— 所以这里线放得宽,告警指向"选择性":真专家只盯一处
#    "只有我能看到的细节",AI 不知道哪处重要所以名词一律贴标签,均匀铺=装饰=假。
SCI_TERM = re.compile(
    r"毛细血管|末梢|神经|细胞|分子|原子|离子|血液|红细胞|白细胞|蛋白|酶|激素|"
    r"热力学|动能|势能|湍流|压强|密度|频率|振幅|电磁|光谱|辐射|粒子|对撞|真空|"
    r"切伦科夫|氧化|还原|催化|燃烧值|参量|矢量|标量|腔体|介质|导体|绝缘|半衰期|"
    r"下丘脑|视网膜|耳膜?内?侧|脑颅|肌肉纤维|生物碱|拟交感")
SCI_LIMIT = 2.5        # 术语命中/千字(叙述层):超过即"知识炫耀/均匀铺"嫌疑
# ② 机制复述:先给感受词,再"那是/也就是"把它解剖一遍 —— 复述三件套的第四种。
MECH_EXPLAIN = re.compile(
    r"(?:那是|那是由于|也就是|实际上是|本质上(?:是)?|原因在于|原理是)[^。]{0,40}?"
    r"(?:毛细血管|末梢|神经|细胞|分子|血液|红细胞|蛋白|热力学|氧化|湍流|压强|频率|电磁|辐射|离子|膜电位|生物碱)")

# ---- 章法同构:跨章检测"每章都从清晨起手、都以对话收尾"的模板感 ----
OPEN_TIME = re.compile(
    r"^(?:清晨|早晨|一大早|天刚|天还没|天亮|夜里|夜色|入夜|傍晚|黄昏|日头|晌午|午后|正午|"
    r"深夜|半夜|次日|翌日|第二天|三日|数日|月光|晨光|天光|天色|风起|风声|大雨|雨|雪|雾)")
FRAME_RUN = 3          # 连续同型章数达到此值即警告


def shingles(text: str, n: int = 3) -> Counter:
    t = re.sub(r"\s+", "", text)
    return Counter(t[i:i + n] for i in range(len(t) - n + 1))


def top_shared(a: Counter, b: Counter, k: int = 3) -> list[str]:
    common = a & b
    grams = sorted(common.elements())
    if not grams:
        return []
    # 取连续 6 字的可读片段:把共享 3-gram 尽量拼接成长片段
    s = "".join(grams)
    seen, out = set(), []
    for m in re.finditer(r"[\u4e00-\u9fff]{6,}", s):
        frag = m.group(0)[:14]
        if frag not in seen:
            seen.add(frag)
            out.append(frag)
        if len(out) >= k:
            break
    return out if out else list(dict.fromkeys(grams))[:k]


def narration_text(text: str) -> str:
    """剥离对白与标题后的纯叙述文本(词汇上限检查用)。"""
    return TITLE_LINE.sub("", DIALOG_SEG.sub("", text))


def narration_metrics(text: str) -> dict | None:
    """叙述句(剥离对白与标题行)的句长节奏。AI 均匀,真人长短交错。"""
    narr = narration_text(text)
    sents = [s.strip() for s in SENT_SPLIT.split(narr) if len(s.strip()) >= 2]
    if not sents:
        return None
    lens = [len(re.sub(r"\s", "", s)) for s in sents]
    mean = sum(lens) / len(lens)
    std = (sum((l - mean) ** 2 for l in lens) / len(lens)) ** 0.5
    return {
        "n": len(lens),
        "mean": mean,
        "median": sorted(lens)[len(lens) // 2],  # 中位数对"个别超长句"不敏感,比均值更接近体感
        "std": std,
        "short_ratio": sum(1 for l in lens if l < SHORT_SENT) / len(lens),
        "longest": max(lens),
        "comma_max": max(s.count("，") + s.count(",") for s in sents),
    }


def sentence_kinds(sent: str) -> set[str]:
    """单句承担的表述功能(动作/感受/判断/总结)。一句可多类。"""
    kinds: set[str] = set()
    if ACTION_LEX.search(sent) or TENSION_LEX.search(sent):
        kinds.add("动作")
    if FEEL_LEX.search(sent):
        kinds.add("感受")
    if JUDGE_LEX.search(sent):
        kinds.add("判断")
    if SUMM_LEX.search(sent):
        kinds.add("总结")
    return kinds


def classify_para(narr: str) -> tuple[str, int, int, str]:
    """段落场景分类:(类型, 动作得分, 紧张词数, 动作词样本)。

    动作:重复出现的动作词(≥2 次/词,总数 ≥3)—— 真打斗节奏;
    紧张:≥3 个不同紧张/追逐/惊恐词 —— 追逐与惊恐段(短句同样合法);
    其余 = 普通(短句堆叠才提示)。启发式,只用于"要不要提示",不用于定罪。
    """
    hits: dict[str, int] = {}
    for m in ACTION_LEX.finditer(narr):
        w = m.group(0)
        hits[w] = hits.get(w, 0) + 1
    action_n = sum(c for c in hits.values() if c >= 2)
    tension_n = len(set(TENSION_LEX.findall(narr)))
    kind = "动作" if action_n >= 3 else ("紧张" if tension_n >= 3 else "普通")
    return kind, action_n, tension_n, "、".join(sorted(set(hits), key=lambda x: -hits[x])[:4])


def paragraph_rhythm(text: str) -> dict:
    """段落节奏:一句一段的排版级 AI 味。

    与 short_sentence_runs 互补:那里看"段内短句成串",这里看"整章被拆成一行一句"。
    统计**全部段落**(含"两匹快马。"这类短提示段) —— 病稿的典型特征正是把本该
    并入上下文的短语也单独成行,所以不能只数长叙述段(实测那样两版无差别)。

    返回 {paras, one_sent, one_ratio, longest_run, run_start_line, density, short20_ratio}。
    density = 段落数 / 千字,句级指标完全看不见的维度。
    short20_ratio = 短段(≤20字)占比,对照真人参考 ≈19%(只报数,不判罪)。
    """
    flags: list[tuple[int, bool]] = []
    short20 = 0
    for idx, raw in enumerate(text.splitlines()):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        sents = [s for s in SENT_SPLIT.split(line) if len(s.strip()) >= 2]
        flags.append((idx + 1, len(sents) <= 1))
        if len(line) <= SHORT_PARA_CHARS:
            short20 += 1
    if not flags:
        return {"paras": 0, "one_sent": 0, "one_ratio": 0.0,
                "longest_run": 0, "run_start_line": 0, "density": 0.0,
                "short20_ratio": 0.0}
    one = sum(1 for _, flag in flags if flag)
    best, cur, start = 0, 0, 0
    for lineno, flag in flags:
        if flag:
            cur += 1
            if cur > best:
                best, start = cur, lineno - cur + 1
        else:
            cur = 0
    wc = count_words(text) or 1
    return {
        "paras": len(flags),
        "one_sent": one,
        "one_ratio": one / len(flags),
        "longest_run": best,
        "run_start_line": start,
        "density": len(flags) / wc * 1000,
        "short20_ratio": short20 / len(flags),
    }


def exposition_runs(text: str) -> list[dict]:
    """连续说明文段:叙述者中断场景,连着讲背景/原理(百科说教的主要形态)。

    单段说明合法(一句带过世界观),**连排**才是病:读者被拉出场景上两段课。
    判据:剥离对白后 ≥EXPO_MIN_CHARS 字 + 无"镜头能看见的物理动作" +
    (含术语/制度词 或 ≥2 个解释连接词)。连续 ≥2 段即报,给行号与原文摘录。
    """
    items: list[tuple[int, str]] = []
    for idx, raw in enumerate(text.splitlines()):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        items.append((idx + 1, line))
    groups: list[list[tuple[int, str]]] = []
    cur: list[tuple[int, str]] = []
    prev_idx = -2
    for pos, (lineno, line) in enumerate(items):
        body = re.sub(r"\s", "", DIALOG_SEG.sub("", line))
        hit = (len(body) >= EXPO_MIN_CHARS
               and not EXPO_ACTION.search(body)
               and (EXPO_TERM.search(body) or len(EXPO_CONN.findall(body)) >= 2))
        if hit and pos == prev_idx + 1:
            cur.append((lineno, line))
        else:
            if len(cur) >= 2:
                groups.append(cur)
            cur = [(lineno, line)] if hit else []
        prev_idx = pos
    if len(cur) >= 2:
        groups.append(cur)
    return [{"first_line": g[0][0], "last_line": g[-1][0],
             "paras": len(g), "sample": g[0][1][:34]} for g in groups]


def bare_dialogue(line: str) -> bool:
    """一段是否"纯对白":引号外没有动作/神态/场景,只有说话标记或标点。

    用于抓"短对话堆砌"——两人对着剧本念台词,问答之间没有画面和情绪递进。
    未闭合的引号(如 `"好。`)也算对白,免得堆砌的末句漏报。
    """
    pos = min((line.find(c) for c in DIALOG_OPEN if c in line), default=-1)
    if pos < 0:
        return False
    prefix = SPEECH_TAG.sub("", TAG_PUNCT.sub("", line[:pos]))
    if prefix:
        return False
    end = max((line.rfind(c) for c in DIALOG_CLOSE if line.rfind(c) > pos), default=-1)
    if end > 0:
        suffix = SPEECH_TAG.sub("", TAG_PUNCT.sub("", line[end + 1:]))
        if suffix:
            return False
    return True


def bare_dialogue_runs(text: str) -> list[dict]:
    """连续纯对白段(≥BARE_DLG_RUN_MIN):短对话连排,中间没有动作/神态穿插。

    例外场景(念信/短信/弹幕/喊口号/论坛留言)本就一句一段,脚本只给信号,
    判定权在审校 —— 详见 webnovel-polish.md 第三节。
    """
    flags: list[tuple[int, bool]] = []
    for idx, raw in enumerate(text.splitlines()):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        flags.append((idx + 1, bare_dialogue(line)))
    out: list[dict] = []
    run: list[int] = []
    for lineno, hit in flags + [(0, False)]:
        if hit:
            run.append(lineno)
        elif len(run) >= BARE_DLG_RUN_MIN:
            out.append({"first_line": run[0], "last_line": run[-1], "n": len(run)})
            run = []
        else:
            run = []
    return out


def spec_list_runs(text: str) -> list[dict]:
    """连续"字段:数值"参数行(≥SPEC_RUN_MIN):清单罗列而非情节。

    系统面板/任务清单是题材刚需,脚本只给行号,人工按例外放行。
    """
    flags: list[tuple[int, str]] = []
    for idx, raw in enumerate(text.splitlines()):
        line = raw.strip()
        if SPEC_LINE.match(line):
            flags.append((idx + 1, line))
    out: list[dict] = []
    run: list[tuple[int, str]] = []
    for item in flags + [(0, "")]:
        # 允许中间夹一个空行(网文里参数行常空行分隔),超过就不算同一张清单
        if item[0] and (not run or item[0] - run[-1][0] <= 2):
            run.append(item)
        else:
            if len(run) >= SPEC_RUN_MIN:
                out.append({"first_line": run[0][0], "last_line": run[-1][0],
                            "n": len(run), "sample": run[0][1][:24]})
            run = [item] if item[0] else []
    return out


def short_sentence_runs(text: str) -> list[dict]:
    """段落级碎句堆叠检测(局部节奏病)。

    全章指标只看到"短句占比/标准差",看不到"普通叙述里连续 5-6 句碎句";
    但短句堆叠在打斗/追逐/惊恐段合法,所以按段落分类:
    动作段/紧张段 → 只提示节奏单调;普通段 → 报碎句堆叠。

    返回按出现顺序的段落线索:
      {"first_line", "last_line", "para_sents", "short_sents", "short_ratio",
       "action_hits", "tension_hits", "action_kind", "action_lex", "func_kinds"}
    只报数+给定位,判定由作者/审校做。
    """
    out: list[dict] = []
    for idx, raw in enumerate(text.splitlines()):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        narr = DIALOG_SEG.sub("", line)
        if len(re.sub(r"\s", "", narr)) < NARR_CHAR_MIN:
            continue  # 纯对白/短提示段不参与
        sents = [s.strip() for s in SENT_SPLIT.split(narr) if len(s.strip()) >= 2]
        if len(sents) < PARA_SENT_MIN:
            continue
        lens = [len(re.sub(r"\s", "", s)) for s in sents]
        shorts = [l < SHORT_SENT for l in lens]
        # 连续短句最长串:短句必须连在一起才算"堆叠",单段"短-长-短-长"不算
        run_best, run_cur, best_start = 0, 0, 0
        for si, is_short in enumerate(shorts):
            if is_short:
                run_cur += 1
                if run_cur > run_best:
                    run_best, best_start = run_cur, si - run_cur + 1
            else:
                run_cur = 0
        if run_best < SHORT_RUN_MIN:
            continue
        ratio = sum(shorts) / len(shorts)
        if ratio < SHORT_RATIO_HINT:
            continue
        kind, action_n, tension_n, lex = classify_para(narr)
        win = sents[best_start:best_start + run_best]
        funcs = sorted({k for sent in win for k in sentence_kinds(sent)})
        out.append({
            "first_line": idx + 1,
            "last_line": idx + 1,
            "para_sents": len(sents),
            "short_sents": sum(shorts),
            "short_ratio": ratio,
            "action_hits": action_n,
            "tension_hits": tension_n,
            "action_kind": kind,
            "action_lex": lex,
            "func_kinds": funcs,
        })
    # 邻接段合并成一段提示(同一个场景被空行切成两段,分报很吵)
    merged: list[dict] = []
    for r in out:
        if merged and r["first_line"] - merged[-1]["last_line"] <= 2 \
                and r["action_kind"] == merged[-1]["action_kind"]:
            m_ = merged[-1]
            m_["last_line"] = r["last_line"]
            m_["para_sents"] += r["para_sents"]
            m_["short_sents"] += r["short_sents"]
            m_["short_ratio"] = m_["short_sents"] / m_["para_sents"]
            m_["action_hits"] += r["action_hits"]
            m_["tension_hits"] = max(m_["tension_hits"], r["tension_hits"])
            m_["func_kinds"] = sorted(set(m_["func_kinds"]) | set(r["func_kinds"]))
            words = set((m_["action_lex"] + "、" + r["action_lex"]).split("、"))
            words.discard("")
            m_["action_lex"] = "、".join(sorted(words))[:40]
        else:
            merged.append(dict(r))
    return merged


def emphasis_runs(text: str, covered: list[dict] | None = None) -> list[dict]:
    """功能短句连排(人为强调感):3-4 句短句鼓点,低于碎句堆叠阈值也要抓。

    典型病样:"他攥拳。手在抖。他明白了。一切都完了。" —— 动作/感受/判断/总结
    各占一句,读起来像强行敲鼓点。≥3 类功能即提示(必然含判断或总结句);
    已被"普通碎句堆叠"告警覆盖的段落不重复报(那里已附功能信息),
    但动作/紧张段里混排判断+总结句仍单独提示 —— 鼓点感与场景无关。
    """
    skip_lines: set[int] = set()
    for r in covered or []:
        if r.get("action_kind") == "普通":
            skip_lines.update(range(r["first_line"], r["last_line"] + 1))
    out: list[dict] = []
    for idx, raw in enumerate(text.splitlines()):
        lineno = idx + 1
        if lineno in skip_lines:
            continue
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        narr = DIALOG_SEG.sub("", line)
        if len(re.sub(r"\s", "", narr)) < EA_CHAR_MIN:
            continue
        sents = [s.strip() for s in SENT_SPLIT.split(narr) if len(s.strip()) >= 2]
        if len(sents) < EA_RUN_MIN:
            continue
        lens = [len(re.sub(r"\s", "", s)) for s in sents]
        shorts = [l < SHORT_SENT for l in lens]
        run_best, run_cur, best_start = 0, 0, 0
        for si, is_short in enumerate(shorts):
            if is_short:
                run_cur += 1
                if run_cur > run_best:
                    run_best, best_start = run_cur, si - run_cur + 1
            else:
                run_cur = 0
        if run_best < EA_RUN_MIN:
            continue
        win = sents[best_start:best_start + run_best]
        funcs = sorted({k for sent in win for k in sentence_kinds(sent)})
        if len(funcs) < 3:
            continue
        kind, action_n, tension_n, lex = classify_para(narr)
        out.append({
            "first_line": lineno,
            "last_line": lineno,
            "run_len": run_best,
            "kinds": funcs,
            "action_kind": kind,
            "action_hits": action_n,
            "tension_hits": tension_n,
            "action_lex": lex,
        })
    return out


def _tension_metrics(text: str) -> dict:
    """叙述层的动作+紧张词密度(次/千字):判定"打斗/追逐/惊恐场景"用。

    只用于豁免高短句占比(这类场景短句成串是节奏选择),不参与定罪。
    """
    narr = narration_text(text)
    n = len(re.sub(r"\s", "", narr)) or 1
    hits = len(ACTION_LEX.findall(narr)) + len(TENSION_LEX.findall(narr))
    return {"hits": hits, "density": hits / n * 1000}


def dup_within_sentences(text: str, min_len: int = 12) -> list[tuple[str, int]]:
    """章内逐字重复句:同一句(≥min_len 字)在本章出现 2 次以上。"""
    cnt = Counter(s.strip() for s in SENT_SPLIT.split(TITLE_LINE.sub("", text))
                  if len(s.strip()) >= min_len)
    return sorted(((s, c) for s, c in cnt.items() if c >= 2), key=lambda x: -x[1])


def sentence_set(text: str, min_len: int = 12) -> set[str]:
    """供跨章逐字重复句检测用的句子集合(标题行除外)。"""
    return {s.strip() for s in SENT_SPLIT.split(TITLE_LINE.sub("", text))
            if len(s.strip()) >= min_len}


def classify_frame(text: str) -> tuple[str, str]:
    """章法同构分类:返回 (开头型, 结尾型)。启发式,供跨章连击检测。"""
    lines = [ln.strip() for ln in text.splitlines()
             if ln.strip() and not ln.strip().startswith("#")]
    if not lines:
        return "空", "空"
    first, last = lines[0], lines[-1]
    if first[0] in "“「『" or "“" in first[:6] or "「" in first[:6] or '"' in first[:6]:
        open_kind = "对话"
    elif OPEN_TIME.match(first):
        open_kind = "时间/天象"
    else:
        open_kind = "动作/其他"
    if last[-1] in "”」』" or last[-1] == '"':
        close_kind = "对话"
    elif last[-1] in "？?":
        close_kind = "问句"
    elif last.endswith("……") or last.endswith("…"):
        close_kind = "省略号"
    elif THEME_SUMMARY.search(last) or EMO_SUMMARY.search(last):
        close_kind = "总结/抒情"
    else:
        close_kind = "动作/其他"
    return open_kind, close_kind


def frame_runs(frames: list[tuple[int, str, str]]) -> list[tuple[int, int, str, str]]:
    """返回连续 ≥FRAME_RUN 章同型的 [(起章, 止章, 位置, 类型)]。默认桶不参与。"""
    out: list[tuple[int, int, str, str]] = []
    for slot, name in ((1, "开头"), (2, "结尾")):
        i = 0
        while i < len(frames):
            j = i
            while j + 1 < len(frames) and frames[j + 1][slot] == frames[i][slot]:
                j += 1
            if j - i + 1 >= FRAME_RUN and frames[i][slot] not in ("动作/其他", "空"):
                out.append((frames[i][0], frames[j][0], name, frames[i][slot]))
            i = j + 1
    return out


def chapter_metrics(text: str) -> dict:
    wc = count_words(text)
    simile = len(SIMILE.findall(text))
    excl = text.count("！") + text.count("!")
    piled = PILED.findall(text)
    notbut = len(NOTBUT.findall(text))
    quotes = [m.start() for m in DIALOG.finditer(text)]
    if len(quotes) >= 2:
        gaps = [b - a for a, b in zip(quotes, quotes[1:])]
        max_gap = max(gaps)
    else:
        max_gap = wc  # 全章几乎无对话
    paras = [ln.strip() for ln in text.splitlines() if ln.strip()]
    last_line = paras[-1] if paras else ""
    runs, run_start, best = [], None, {"n": 0, "start": ""}
    prev = None
    for p in paras:
        head = p[:2]
        if head == prev:
            if head == run_start:
                pass
        prev_run = runs[-1] if runs else None
        if prev_run and prev_run["start"] == head:
            prev_run["n"] += 1
        else:
            runs.append({"start": head, "n": 1})
        prev = head
    if runs:
        best = max(runs, key=lambda r: r["n"])
    fruns = short_sentence_runs(text)  # 段落级碎句堆叠(命名避开上面的段首连击 runs)
    return {
        "wc": wc,        "simile_density": simile / wc * 1000 if wc else 0,
        "simile_count": simile,
        "excl_density": excl / wc * 1000 if wc else 0,
        "piled": piled,
        "notbut": notbut,
        "max_gap": max_gap,
        "start_run": best,
        # 节奏加速副词(打斗章的万能加速器):密度而非次数,单词合法、频率才是病
        "pacer": len(PACER.findall(text)),
        "pacer_density": len(PACER.findall(text)) / wc * 1000 if wc else 0,
        "pacer_phrase": len(PACER_PHRASE.findall(text)),
        "connector": len(CONNECTOR.findall(text)),
        "connector_density": len(CONNECTOR.findall(text)) / wc * 1000 if wc else 0,
        # 复述类:演完了还要再总结一遍(情绪/主题/潜台词翻译)
        "emo": len(EMO_SUMMARY.findall(text)),
        "theme": len(THEME_SUMMARY.findall(text)),
        "dialog_explain": len(DIALOG_EXPLAIN.findall(text)),
        # 句长节奏 / 标点习惯 / 感官配比 / 章内逐字重复
        "sent": narration_metrics(text),
        # 段落级碎句堆叠(局部节奏病;含动作段/紧张段区分,只提示不改稿)
        "short_runs": fruns,
        # 功能短句连排(3-4 句鼓点;低于碎句阈值也要抓,人为强调感;已被 runs 覆盖的段不重复报)
        "emphasis": emphasis_runs(text, covered=fruns),
        # 动作+紧张词密度(打斗/追逐/惊恐场景豁免用;校准见 ai-taste)
        "tension": _tension_metrics(text),
        "dash": text.count("——"),
        "ellipsis": text.count("……"),
        "punct_repeat": [m.group(0) for m in PUNCT_REPEAT.finditer(text)],
        "halfwidth": HALFWIDTH_CJK.findall(text),
        "sense": {k: len(rx.findall(text)) for k, rx in SENSES.items()},
        "dup_within": dup_within_sentences(text),
        # 叙述层黑话密度(词汇上限:剥离对白后统计)
        "buzz": NARR_BUZZ.findall(narration_text(text)),
        # 术语腔(叙述层):科技术语密度 + 机制复述
        "sci": SCI_TERM.findall(narration_text(text)),
        "mech_expl": [m.group(0) for m in MECH_EXPLAIN.finditer(narration_text(text))],
        # 人味意图代标(可数的两项:对话失败/受挫代价;另报沉默)
        "quota": quota_proxies(text),
        # 段落节奏(一句一段)与连续说明文段 —— 句级指标看不见的排版/信息密度病
        "para": paragraph_rhythm(text),
        "expo": exposition_runs(text),
        # 投稿前文字与排版自查(网文平台硬约束;只报信号,例外场景人工判)
        "piled_stack": [m.group(0) for m in PILED_STACK.finditer(text)],
        "decor_sym": DECOR_SYM.findall(text),
        "bare_dlg": bare_dialogue_runs(text),
        "spec_runs": spec_list_runs(text),
        "broken_end": bool(CH_BREAK.search(last_line)),
    }


def repeat_baseline(texts: dict[int, str], window: int = 5) -> float:
    """全书自相似基线:所有可比较章节对的 3-gram 包含率中位数。

    绝对阈值(如 0.30)对中文长篇不可达 —— 实测一本 28 章的书峰值只有 12%。
    用自身基线做相对判定,任何书都能自动定标。
    """
    nums = sorted(texts)
    vals: list[float] = []
    for i, n in enumerate(nums):
        a = shingles(texts[n])
        total = max(1, sum(a.values()))
        for pn in nums[max(0, i - window):i]:
            vals.append(sum((a & shingles(texts[pn])).values()) / total)
    if not vals:
        return 0.0
    return vals[len(vals) // 2]


def quota_window_hint(texts_by_n: dict[int, str], n: int, window: int = 3) -> str | None:
    """近 window 章的人味均摊提示(代标,展示型,不扣分)。

    人味四类改为"章功能推荐 + 弧级分布"后,单章双零不再必然有问题;但若最近
    window 章全部"对话失败 0 且受挫 0",仍应提示审校按弧细纲「人味分布」核 ——
    这比单章双零更接近"角色永远不失手"的实态。
    """
    rows = sorted(k for k in texts_by_n if k <= n)[-window:]
    if len(rows) < 2:
        return None
    dlg = setback = 0
    for k in rows:
        q = chapter_metrics(texts_by_n[k]).get("quota") or {}
        dlg += q.get("dlg_fail", 0)
        setback += q.get("setback", 0)
    if dlg == 0 and setback == 0 and len(rows) >= 3:
        return (f"近 {len(rows)} 章人味均摊:对话失败 {dlg}、受挫代价 {setback} —— "
                f"窗口双零,角色连续 {len(rows)} 章一个没失手;对照章计划「人味意图」"
                f"与弧细纲「人味分布」核是否已按弧规划落实(代标,不定罪)")
    return None


def report_chapter(n: int, text: str, prevs: dict[int, str], window: int,
                   threshold: float) -> tuple[list[str], list[str]]:
    oks, warns = [], []
    m = chapter_metrics(text)
    oks.append(f"字数 {m['wc']}")
    if m["simile_density"] > SIMILE_LIMIT:
        warns.append(f"比喻密度 {m['simile_density']:.1f}/千字(>{SIMILE_LIMIT}),本章 {m['simile_count']} 处 —— 砍掉一半,或换成事实")
    else:
        oks.append(f"比喻密度 {m['simile_density']:.1f}/千字")
    if m["excl_density"] > EXCL_LIMIT:
        warns.append(f"感叹号 {m['excl_density']:.1f} 个/千字(>{EXCL_LIMIT})—— 让事实替感叹号干活")
    else:
        oks.append(f"感叹号密度 {m['excl_density']:.1f}/千字")
    if len(m["piled"]) > PILED_LIMIT:
        warns.append(f"形容词堆砌 {len(m['piled'])} 处(>{PILED_LIMIT}),如:{'; '.join(m['piled'][:2])}")
    elif m["piled"]:
        oks.append(f"形容词堆砌 {len(m['piled'])} 处(≤{PILED_LIMIT})")
    else:
        oks.append("形容词堆砌 0 处")
    if m["notbut"] > NOTBUT_LIMIT:
        warns.append(f"'不是X,而是Y'句式 {m['notbut']} 处(>{NOTBUT_LIMIT})")
    else:
        oks.append(f"'不是X而是Y' {m['notbut']} 处")
    if m["max_gap"] > DIALOG_GAP_LIMIT:
        warns.append(f"最长无对话 {m['max_gap']} 字(>{DIALOG_GAP_LIMIT})—— 长段独白里塞一句打断")
    else:
        oks.append(f"最长无对话 {m['max_gap']} 字")
    if m["start_run"]["n"] >= START_RUN_LIMIT:
        warns.append(f"连续 {m['start_run']['n']} 段以「{m['start_run']['start']}」开头 —— 排比腔,打散")
    else:
        oks.append("段落开头无连击")

    # --- 节奏加速副词:打斗章的万能加速器(词都合法,频率才是病)---
    if m["pacer_density"] > PACER_LIMIT:
        warns.append(f"节奏加速副词 {m['pacer_density']:.1f}/千字(>{PACER_LIMIT}),本章 {m['pacer']} 处"
                     f"(瞬间/猛地/陡然/骤然…)—— 打斗章可放宽至 3.5,文戏不放宽;"
                     f"改法:删掉加速器,把动作本身写清楚")
    else:
        oks.append(f"节奏加速副词 {m['pacer_density']:.1f}/千字")
    if m["pacer_phrase"] > PACER_PHRASE_LIMIT:
        warns.append(f"'在……的瞬间'句式 {m['pacer_phrase']} 处(>{PACER_PHRASE_LIMIT})—— 万能从句,拆成两个动作")
    else:
        oks.append(f"'在……的瞬间' {m['pacer_phrase']} 处")
    if m["connector_density"] > CONNECTOR_LIMIT:
        warns.append(f"章法连接词 {m['connector_density']:.1f}/千字(>{CONNECTOR_LIMIT})"
                     f"(然而/与此同时/不知为何)—— 用空行直接切场景")
    else:
        oks.append(f"章法连接词 {m['connector_density']:.1f}/千字")

    # --- 复述类:演完了再总结一遍 ---
    for key, limit, label, tip in (
        ("emo", EMO_SUMMARY_LIMIT, "情绪总结", "删掉抽象情绪句,让动作自己说完"),
        ("theme", THEME_SUMMARY_LIMIT, "主题总结", "违反章末三禁,删掉或换成动作收尾"),
        ("dialog_explain", DIALOG_EXPLAIN_LIMIT, "对话后解释", "对话已经说清了,别再用神情词翻译潜台词"),
    ):
        if m[key] > limit:
            warns.append(f"{label} {m[key]} 处(>{limit})—— {tip}")
        elif m[key]:
            oks.append(f"{label} {m[key]} 处")
        else:
            oks.append(f"{label} 0 处")

    # --- 句长节奏:AI 的句子长度向均值聚集,真人长短交错 ---
    sent = m["sent"]
    if sent and sent["n"] >= 20:
        if sent["short_ratio"] < SHORT_RATIO_MIN:
            warns.append(f"短句占比 {sent['short_ratio']:.0%}(<{SHORT_RATIO_MIN:.0%})"
                         f"—— 句长向均值聚集,是 AI 的'均匀感';紧张处用短句断,长短交替")
        else:
            oks.append(f"短句占比 {sent['short_ratio']:.0%}")
        if sent["std"] < STD_MIN:
            warns.append(f"句长标准差 {sent['std']:.1f} 字(<{STD_MIN:g})—— 通篇一个调,长短句缺少交错")
        else:
            oks.append(f"句长标准差 {sent['std']:.1f} 字")
        if sent["longest"] > LONG_SENT:
            warns.append(f"最长句 {sent['longest']} 字(>{LONG_SENT})—— 长句口条:读一遍,断不开就拆成两三句")
        if sent["comma_max"] >= COMMA_RUN:
            warns.append(f"单句逗号最多 {sent['comma_max']} 个(≥{COMMA_RUN})—— 一逗到底,给句子留出口")
        oks.append(f"叙述句 {sent['n']} 句,均长 {sent['mean']:.1f} 字,中位 {sent['median']} 字"
                   f"({HUMAN_REF_SOURCE}中位 ≈{HUMAN_REF_SENT_MEDIAN:g} 字 —— 只对照不判罪;连续整书远低于此"
                   f"=电报体倾向,先复核技法是否在奖励短句)")

    # --- 段落节奏:一句一段(句级指标完全看不见的排版级 AI 味)---
    # 单句率只报数不作定罪依据(对白密集章天然偏高);定罪看段密度与最长连续串。
    para = m["para"]
    if para["paras"] >= 20:
        if para["density"] > PARA_DENSITY_MAX:
            warns.append(f"段密度 {para['density']:.0f}/千字(>{PARA_DENSITY_MAX:g},"
                         f"全章 {para['paras']} 段 / {m['wc']} 字)"
                         f"—— 段落被切得过碎,接近'一句一段'。合段不删字:把同一意群的"
                         f"句子并回去,只让落锤句单独成段")
        elif para["density"] > PARA_DENSITY_WARN:
            oks.append(f"段密度 {para['density']:.0f}/千字(偏高但在容差内)")
        else:
            oks.append(f"段密度 {para['density']:.0f}/千字")
        if para["longest_run"] > ONE_SENT_RUN_MAX:
            warns.append(f"单句段连排:连续 {para['longest_run']} 个段落各只有一句(起始第 "
                         f"{para['run_start_line']} 行,>{ONE_SENT_RUN_MAX})"
                         f"—— 整片场景被拆成一行一句,每句权重相同、强调失效。"
                         f"按意群合并相邻段(一个动作+一个反应+一句判断),留 2-3 处落锤句")
        else:
            oks.append(f"单句段 {para['one_ratio']:.0%},最长连续 {para['longest_run']} 段;"
                       f"短段(≤{SHORT_PARA_CHARS}字)占比 {para['short20_ratio']:.0%}"
                       f"({HUMAN_REF_SOURCE} ≈{HUMAN_REF_SHORT_PARA:.0%} —— 对白密集章天然偏高,只对照不判罪)")

    # --- 连续说明文段:叙述者中断场景连讲两段以上背景/原理 ---
    for e in m["expo"]:
        warns.append(f"连续说明文段:第 {e['first_line']}-{e['last_line']} 行"
                     f"({e['paras']} 段无人物动作)如「{e['sample']}…」—— "
                     f"读者被拉出场景上课。改法:只留一句最关键的,其余删掉或改由角色"
                     f"在动作里说出来(问一句、骂一句、试错一次);术语删掉后画面和决定"
                     f"都没少=装饰")

    # --- 段落级碎句堆叠:全章指标抓不到的局部节奏病(区分普通叙述与打斗/紧张段)---
    for r in m["short_runs"]:
        span = f"第 {r['first_line']} 行" if r["first_line"] == r["last_line"] else \
            f"第 {r['first_line']}-{r['last_line']} 行"
        detail = (f"段内 {r['para_sents']} 句、短句 {r['short_sents']} 句"
                  f"({r['short_ratio']:.0%}),连续短句 ≥{SHORT_RUN_MIN}")
        funcs = r.get("func_kinds") or []
        fnote = (f";短句混排了 {'/'.join(funcs)} {len(funcs)} 类功能句"
                 if len(funcs) >= 3 else "")
        if r["action_kind"] in ("动作", "紧张"):
            label = "动作段" if r["action_kind"] == "动作" else "紧张段"
            oks.append(f"{label}短句密集:{span}({detail};动作词 {r['action_hits']} 处"
                       f"「{r['action_lex']}」/紧张词 {r['tension_hits']} 个)"
                       f"—— 短句成串在此类场景合法;若整章连片,人工复核是否节奏单调{fnote}")
        else:
            warns.append(f"普通叙述碎句堆叠:{span}({detail};动作词仅 {r['action_hits']} 处"
                         f"「{r['action_lex']}」)—— 不像打斗/追逐/惊恐节奏,是碎句病。"
                         f"改法:用一两句长句把相邻动作串起来,或把两句并成一句;"
                         f"先人工复核:这里是修辞性停顿还是机械断句?{fnote}")

    # --- 功能短句连排(3-4 句鼓点):低于碎句堆叠阈值的人为强调感 ---
    for e in m["emphasis"]:
        kinds = "/".join(e["kinds"])
        span = f"第 {e['first_line']} 行"
        hard = "判断" in e["kinds"] and "总结" in e["kinds"]
        if e["action_kind"] in ("动作", "紧张") and not hard:
            oks.append(f"{'动作' if e['action_kind'] == '动作' else '紧张'}段功能短句连排:{span}"
                       f"(连续 {e['run_len']} 句短句覆盖 {kinds})—— 打斗/追逐节奏里动作+感受短句合法;"
                       f"若整章连片,人工复核是否敲鼓点")
        elif e["action_kind"] in ("动作", "紧张"):
            warns.append(f"功能短句连排(动作场景内的判断+总结鼓点):{span}"
                         f"(连续 {e['run_len']} 句短句覆盖 {kinds})—— 打斗里混入"
                         f"「他明白了/一切都完了」这类短句最像人为强调;"
                         f"建议判断改由动作带出、总结句删掉只留画面;先人工复核")
        else:
            warns.append(f"功能短句连排(人为强调感):{span}(连续 {e['run_len']} 句短句覆盖 "
                         f"{kinds})—— 动作、感受、判断、总结各占一句会读成强行鼓点;"
                         f"建议把其中 2-3 句并成复合句,或删掉总结句只留画面;"
                         f"先人工复核:此处是否刻意强调?")

    # --- 反方向:全章短句占比过高(校准:成稿 12%-40%;打斗/追逐/惊恐场景豁免)---
    if sent and sent["n"] >= 20 and sent["short_ratio"] > SHORT_RATIO_MAX:
        th = m["tension"]
        if th["density"] >= TENSION_DENSITY_MIN:
            oks.append(f"短句占比 {sent['short_ratio']:.0%}(高)—— 动作/紧张词密度 "
                       f"{th['density']:.1f}/千字,视为打斗/追逐/惊恐节奏;人工复核是否单调")
        else:
            warns.append(f"短句占比 {sent['short_ratio']:.0%}(>{SHORT_RATIO_MAX:.0%})且动作/紧张密度低"
                         f"({th['density']:.1f}/千字<{TENSION_DENSITY_MIN:g})—— 普通叙述被拆成碎句:"
                         f"把相邻短句并成复合句,只在最强的一两处保留强调;"
                         f"先人工复核:短句是刻意节奏还是机械断句?")

    # --- 标点习惯:习惯成立可放宽(voice.md 注明),机械错误一律改 ---
    wcs = m["wc"] or 1
    if m["dash"] / wcs * 1000 > DASH_LIMIT:
        warns.append(f"破折号 {m['dash'] / wcs * 1000:.1f}/千字(>{DASH_LIMIT:g})—— 解释癖;"
                     f"个人风格确需,在 voice.md 注明后放宽")
    else:
        oks.append(f"破折号 {m['dash'] / wcs * 1000:.1f}/千字")
    if m["ellipsis"] / wcs * 1000 > ELLIPSIS_LIMIT:
        warns.append(f"省略号 {m['ellipsis'] / wcs * 1000:.1f}/千字(>{ELLIPSIS_LIMIT:g})—— 留白依赖;"
                     f"把话说完,或换动作收尾")
    else:
        oks.append(f"省略号 {m['ellipsis'] / wcs * 1000:.1f}/千字"
                   f"({HUMAN_REF_SOURCE} ≈{HUMAN_REF_ELLIPSIS:g}/千字,对白内为主 —— 0 也不是美德,"
                   f"把话截在半截本就是真人的说话方式之一)")
    if m["punct_repeat"]:
        warns.append(f"重复标点 {len(m['punct_repeat'])} 处(如「{'」「'.join(m['punct_repeat'][:2])}」)"
                     f"—— 机械错误,顺手改掉")
    if m["halfwidth"]:
        warns.append(f"半角标点夹在汉字间 {len(m['halfwidth'])} 处(如「{'」「'.join(m['halfwidth'][:3])}」)"
                     f"—— 统一成全角")

    # --- 投稿前文字与排版自查(网文平台硬约束;信号层,例外场景人工放行)---
    # 详见 references/webnovel-polish.md。脚本不判"画面感",只把可疑形态摆出来。
    for s in m["piled_stack"][:2]:
        warns.append(f"抽象形容叠用:「{s[:30]}…」—— 画面感测试:读者能想出具体画面吗?"
                     f"不能就只留最准的一个,其余删成身体反应/动作(webnovel-polish.md 一)")
    if len(m["decor_sym"]) > DECOR_LIMIT:
        uniq = "、".join(sorted(set(m["decor_sym"]))[:8])
        warns.append(f"装饰符号 {len(m['decor_sym'])} 处(>{DECOR_LIMIT},{uniq})—— "
                     f"正文只用常规标点;★/△/√ 这类当装饰用的改成叙述句。"
                     f"系统面板/等级标记是题材刚需时人工放行")
    for r in m["bare_dlg"][:2]:
        warns.append(f"短对话连排:第 {r['first_line']}-{r['last_line']} 行连续 {r['n']} 段纯对白"
                     f"无动作/神态穿插 —— 像两人念剧本;每两三句插一个可见动作,"
                     f"合并水词(webnovel-polish.md 三)。念信/短信/弹幕/喊口号场景豁免")
    for r in m["spec_runs"][:2]:
        warns.append(f"参数清单罗列:第 {r['first_line']}-{r['last_line']} 行连续 {r['n']} 行"
                     f"「{r['sample']}…」—— 把参数融进人物的动作和对话,只留影响决定的关键项。"
                     f"系统面板/任务列表例外,人工放行")
    if m["broken_end"]:
        warns.append("章末断在句中:最后一段以句中标点(，/、/；/：)收尾 —— "
                     "疑似为造卡点强行分章;改在完整句末或悬念成立处断章(webnovel-polish.md 五)")

    # --- 感官通道配比:AI 只写"看见",真人写气味/声音/触感/冷热疼痒 ---
    nonvis = sum(v for k, v in m["sense"].items() if k != "视觉")
    nonvis_d = nonvis / wcs * 1000
    if nonvis_d < NONVISUAL_MIN:
        warns.append(f"全视觉叙事:非视觉感官 {nonvis_d:.1f}/千字(<{NONVISUAL_MIN:g})"
                     f"—— 加一处气味、声音或体感,世界就立体了")
    else:
        oks.append(f"非视觉感官 {nonvis_d:.1f}/千字")
    oks.append("感官通道(处):" + "、".join(f"{k} {v}" for k, v in m["sense"].items()))

    # --- 章内逐字重复句:复读自己 ---
    for s, c in m["dup_within"][:2]:
        warns.append(f"章内逐字重复句 ×{c}:「{s[:20]}」—— 复读自己,换写法或删")

    # --- 叙述层黑话(词汇上限):叙述越过视角角色的眼睛 ---
    buzz = m["buzz"]
    bd = len(buzz) / wcs * 1000
    if buzz:
        uniq = "、".join(sorted(set(buzz)))
        if bd > BUZZ_LIMIT:
            warns.append(f"叙述层黑话 {bd:.1f}/千字(>{BUZZ_LIMIT:g}):{uniq} —— "
                         f"这些词从叙述冒出来=作者越权;问『这个角色说得出吗』,换他的词"
                         f"(专业词只该在懂它的人嘴里;机构黑话严禁入正文)")
        else:
            oks.append(f"叙述层黑话 {uniq}({bd:.1f}/千字,低频可留)")

    # --- 术语腔:科学词从叙述层冒出来 + 感受词后解剖一遍 ---
    # 注意:脑内层(角色的念头)里的术语是合法方言,正则分不出脑内/摄像机,
    # 所以这里只报数+给方向,判定权在审校(问"删掉术语,画面和决定少了吗?")。
    sci = m["sci"]
    sd = len(sci) / wcs * 1000
    if sd > SCI_LIMIT:
        warns.append(f"科技术语密度 {sd:.1f}/千字(>{SCI_LIMIT:g}):{'、'.join(sorted(set(sci))[:8])} —— "
                     f"真专家只盯一处『只有我能看到的细节』;三句每句都挂术语=均匀装饰。"
                     f"改法:留最准的那一个,其余删成画面(高能切伦科夫蓝光→水池里浮着的那种蓝)")
    elif sci:
        oks.append(f"科技术语 {len(sci)} 处({sd:.1f}/千字,在配额内)")
    for s in m["mech_expl"][:2]:
        warns.append(f"机制复述:「{s[:26]}…」—— 先给感受再解剖一遍(复述第四种);"
                     f"『冷』已经说完了,后面的生理学是换个说法再说一次,整句删")

    # --- 人味意图代标(可数的两项;全零才提示,交盲审重点核验,不硬扣分) ---
    q = m["quota"]
    if q["dlg_fail"] == 0 and q["setback"] == 0:
        warns.append("人味代标:对话失败 0、受挫代价 0 —— 本章'太干净'(对话全成功/无人吃亏),"
                     "盲审 D7 对照「人味意图」与弧细纲「人味分布」核验;沉默回避也仅 "
                     f"{q['silence']} 处")
    else:
        oks.append(f"人味代标:对话失败 {q['dlg_fail']} / 受挫代价 {q['setback']} / "
                   f"沉默回避 {q['silence']}(代标,盲审据此定夺)")

    a = shingles(text)
    worst, worst_n, frag = 0.0, None, []
    for pn in sorted(prevs, reverse=True)[:window]:
        b = shingles(prevs[pn])
        inter = a & b
        cont = sum(inter.values()) / max(1, sum(a.values()))
        if cont > worst:
            worst, worst_n = cont, pn
            frag = top_shared(a, b)
    if worst_n is not None:
        if worst > threshold:
            warns.append(f"复读率 {worst:.0%}(vs 第{worst_n}章,基线阈值{threshold:.0%})"
                         f"—— 共享片段:{'; '.join(frag)};同素材必须换角度")
        else:
            oks.append(f"复读率峰值 {worst:.0%}(vs 第{worst_n}章,基线阈值{threshold:.0%})")
    return oks, warns


def book_catchphrases(texts: list[tuple[int, str]], min_chapters: int, top: int = 12,
                      nouns: set[str] | None = None) -> tuple[list[tuple[str, int, int]], list[str]]:
    """跨章高频 4 字短语:出现在至少 min_chapters 个不同章节才算'口头禅'。

    返回值 (榜单, 套话清单)。含设定专名的短语(如"青云剑宗"/"微观神念")是正常指代;
    不含专名的(如"勾起一抹")是写作套话 —— 这类才是新章要主动避开的,并进判定。
    """
    nodes = nouns or set()
    per_gram = {}
    for n, text in texts:
        grams = set()
        for run in CJK.findall(PUNCT.sub("\x00", text)):
            for i in range(len(run) - 3):
                grams.add(run[i:i + 4])
        for g in grams:
            per_gram.setdefault(g, set()).add(n)
    scored = [(g, len(chs), len(chs)) for g, chs in per_gram.items() if len(chs) >= min_chapters]
    scored.sort(key=lambda x: (-x[1], x[0]))
    tics = [g for g, _, _ in scored if not any(n in g for n in nodes)]
    return scored[:top], tics


def main() -> int:
    force_utf8_stdio()
    ap = argparse.ArgumentParser(description="AI 味与复读统计")
    ap.add_argument("project")
    ap.add_argument("--chapter", type=int, help="体检指定章")
    ap.add_argument("--all", action="store_true", help="逐章体检全部章节(概览表)")
    ap.add_argument("--window", type=int, default=5, help="复读检测回看章数(默认 5)")
    ap.add_argument("--threshold", type=float, default=None,
                    help="复读率警报阈值;缺省=全书基线中位数×1.8(不低于 0.15)")
    args = ap.parse_args()
    project = Path(args.project)
    load_human_ref_override(project)  # 项目级专属锚点覆盖内置真人参考(无文件则不生效)

    book = load_json(project / "book.json")
    done = sorted(book.get("completed_chapters", []))
    texts: dict[int, str] = {}
    for n in done:
        f = ch_path(project, n)
        if f.exists():
            texts[n] = read_text(f)
    # 写作中的未回写章也纳入体检对象
    for f in sorted((project / "chapters").glob("*.md")):
        try:
            n = int(f.stem)
        except ValueError:
            continue
        if n not in texts:
            texts[n] = read_text(f)

    if not texts:
        print("没有可体检的章节。")
        return 0

    baseline = repeat_baseline(texts, args.window)
    threshold = args.threshold if args.threshold is not None else max(REPEAT_FLOOR, baseline * REPEAT_FACTOR)

    if args.all:
        print(f"{'章':>4} {'字数':>6} {'比喻/千':>7} {'感叹/千':>7} {'加速/千':>7} {'连接/千':>7} "
              f"{'堆砌':>4} {'不是而是':>6} {'短句%':>6} {'非视/千':>7} {'黑话/千':>7} {'术语/千':>7}")
        issues_summary: list[str] = []
        for n in sorted(texts):
            m = chapter_metrics(texts[n])
            sent = m["sent"]
            wc = m["wc"] or 1
            nonvis = sum(v for k, v in m["sense"].items() if k != "视觉") / wc * 1000
            buzz_d = len(m["buzz"]) / wc * 1000
            sci_d = len(m["sci"]) / wc * 1000
            mech_cnt = len(m["mech_expl"])

            reasons: list[str] = []
            if m["simile_density"] > SIMILE_LIMIT:
                reasons.append(f"比喻{m['simile_density']:.1f}")
            if m["excl_density"] > EXCL_LIMIT:
                reasons.append(f"感叹{m['excl_density']:.1f}")
            if m["pacer_density"] > PACER_LIMIT:
                reasons.append(f"加速{m['pacer_density']:.1f}")
            if m["connector_density"] > CONNECTOR_LIMIT:
                reasons.append(f"连接{m['connector_density']:.1f}")
            if len(m["piled"]) > PILED_LIMIT:
                reasons.append(f"堆砌{len(m['piled'])}")
            if m["notbut"] > NOTBUT_LIMIT:
                reasons.append(f"不是而是{m['notbut']}")
            if m["max_gap"] > DIALOG_GAP_LIMIT:
                reasons.append(f"无对话{m['max_gap']}字")
            if m["start_run"]["n"] >= START_RUN_LIMIT:
                reasons.append(f"同头段{m['start_run']['n']}")
            if sent and sent["n"] >= 20 and (sent["short_ratio"] < SHORT_RATIO_MIN or sent["std"] < STD_MIN):
                reasons.append("句长僵硬")
            if sent and sent["n"] >= 20 and sent["short_ratio"] > SHORT_RATIO_MAX \
                    and m["tension"]["density"] < TENSION_DENSITY_MIN:
                reasons.append("短句过密")
            if any(r["action_kind"] == "普通" for r in m["short_runs"]):
                reasons.append("碎句堆叠")
            if any(e["action_kind"] == "普通" for e in m["emphasis"]):
                reasons.append("功能连排")
            if nonvis < NONVISUAL_MIN:
                reasons.append("非视觉不足")
            if m["punct_repeat"] or m["halfwidth"]:
                reasons.append("标点缺陷")
            if buzz_d > BUZZ_LIMIT:
                reasons.append(f"叙述黑话{buzz_d:.1f}")
            if sci_d > SCI_LIMIT:
                reasons.append(f"术语密度{sci_d:.1f}")
            if mech_cnt > 0:
                reasons.append(f"机制复述{mech_cnt}处")
            if m["para"]["density"] > PARA_DENSITY_MAX:
                reasons.append(f"段密度{m['para']['density']:.0f}")
            if m["para"]["longest_run"] > ONE_SENT_RUN_MAX:
                reasons.append(f"单句段连排{m['para']['longest_run']}")
            if m["expo"]:
                reasons.append(f"说明文段{len(m['expo'])}组")

            flag = " ⚠" if reasons else ""
            if reasons:
                issues_summary.append(f"第 {n} 章: {', '.join(reasons)}")

            sr = f"{sent['short_ratio']:.0%}" if sent else "-"
            print(f"{n:>4} {m['wc']:>6} {m['simile_density']:>7.1f} {m['excl_density']:>7.1f} "
                  f"{m['pacer_density']:>7.1f} {m['connector_density']:>7.1f} "
                  f"{len(m['piled']):>4} {m['notbut']:>6} "
                  f"{sr:>6} {nonvis:>7.1f} {buzz_d:>7.1f} {sci_d:>7.1f}{flag}")
        if issues_summary:
            print("\n告警章节定位汇总:")
            for issue in issues_summary:
                print(f"  ⚠ {issue}")
    else:
        if args.chapter:
            n = args.chapter
            if n not in texts:
                print(f"ERROR: 第 {n} 章无正文", file=sys.stderr)
                return 1
        else:
            pending = [n for n in texts if n not in done]
            n = max(pending) if pending else max(texts)
        prevs = {k: v for k, v in texts.items() if k < n}
        oks, warns = report_chapter(n, texts[n], prevs, args.window, threshold)
        hint = quota_window_hint(texts, n)
        if hint:
            warns.append(hint)
        # 黑名单绕行:规则不命中,但其核心语素在本章大面积出现
        for rule, gram, cnt in blacklist_variants(texts[n], load_blacklist(project),
                                                  min_count=3):
            warns.append(f"疑似黑名单绕行 [{rule}] → 「{gram}」本章 {cnt} 次 —— 换个写法不等于改掉句式")
        print(f"# 文风体检:第 {n} 章")
        for line in oks:
            print(f"  ✓ {line}")
        for line in warns:
            print(f"  ⚠ {line}")
        print(f"结论:{'PASS' if not warns else f'{len(warns)} 项警告(风格建议,由审校定夺)'}")
        print(f"  (复读基线:全书两两中位数 {baseline:.0%} × {REPEAT_FACTOR} = {threshold:.0%})")

        # 章法同构(跨章):单章报告看不见"每章都从清晨起手、都以总结收尾"的模板感
        frames = [(k, *classify_frame(v)) for k, v in sorted(texts.items())]
        tail = frames[-6:]
        print(f"\n# 章法同构(近 {len(tail)} 章;连续 ≥{FRAME_RUN} 章同型即模板感)")
        for k, ok_, ck in tail:
            print(f"  - 第{k}章:开[{ok_}] 收[{ck}]")
        for a_, b_, name, label in frame_runs(frames):
            span = f"第{a_}-{b_}章连续 {b_ - a_ + 1} 章" if a_ != b_ else f"第{a_}章"
            print(f"  ⚠ {span}{name}都是[{label}] —— 章法同构,换一种起法/收法")

        # 逐字重复句(跨章):复用金句 = 复读,与复读率(3-gram)互补的高精度信号
        cur = sentence_set(texts[n])
        dup: list[tuple[int, str]] = []
        for pn in sorted(prevs, reverse=True):
            for s in sorted(cur & sentence_set(prevs[pn])):
                dup.append((pn, s))
                cur.discard(s)
        if dup:
            print("\n# 跨章逐字重复句(与既往章的完全重复)")
            for pn, s in dup[:3]:
                print(f"  ⚠ 与第{pn}章逐字重复:「{s[:24]}」—— 换写法或删")

    # 全书口头禅镜像:含设定专名的是正常指代,不含的才是要主动避开的写作套话
    pool = [(n, t) for n, t in sorted(texts.items())]
    min_ch = max(3, len(pool) // 3)
    phrases, tics = book_catchphrases(pool, min_ch, nouns=proper_nouns(project))
    if phrases:
        print(f"\n# 全书口头禅镜像(跨 ≥{min_ch} 章;这些是'你自己写滥的',新章主动避开)")
        for g, chapters, _ in phrases:
            mark = " ← 写作套话" if g in tics else ""
            print(f"  - {g}(出现于 {chapters} 章){mark}")
    if tics:
        print(f"\n# 套话判定:全书共 {len(tics)} 条套话(含设定专名的已排除,不计);"
              f"上表标 ← 的即其中跨章数最高的几条。审校 D7 据此核对最新章是否复用了它们。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
