"""
法律引證與裁判真實性逐字驗證閘門 (Citation & Hallucination Verifier v3)
====================================================================

解決核心痛點：
1. 嚴禁模型虛構假法條、廢止法條
2. 判決案號必須真實存在（本地語料庫 + 司法院即時庫查核）
3. 判決引文必須能在判決全文中逐字查證核驗，查無即標示紅字警告！
4. 計算「引證真實度審計指標 (Citation Integrity Score)」
"""

import difflib
import logging
import re
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Any

log = logging.getLogger("legaltech.verifier")


def get_module_root() -> Path:
    p = Path(__file__).resolve().parent
    for _ in range(5):
        if (p / "pyproject.toml").exists() or (p / "config" / "module.json").exists() or (p / "SKILL.md").exists():
            return p
        p = p.parent
    return Path(__file__).resolve().parents[3]


MODULE_ROOT = get_module_root()
STATUTE_DB_PATH = MODULE_ROOT / "data" / "cache" / "legaltech.db"

# 台灣裁判字號正則：如 114年度訴字第5778號、108年度台上字第1234號、110年度勞上字第50號
RE_JUDGMENT_ID = re.compile(r"(\d{2,3})\s*年度?\s*([^\d\s號]+(?:字)?)\s*第\s*(\d+)\s*號")

# 法規引用正則：如《勞動基準法》第 14 條、專利法第 96 條第 1 項、民法第 254 條、民法第425條
RE_STATUTE_CITATION = re.compile(
    r"(?:《)?([^\s《》、，。\d]+(?:法|條例|規則|細則|標準|辦法))(?:》)?\s*第\s*(\d+(?:之\d+)?)\s*條"
)

# 引言抽取正則：判決引號（「...」或 “...” 或 『...』）
RE_QUOTATION = re.compile(r"[「“『]([^\n「」“”『』]{6,200})[」”』]")


class CitationVerifier:
    """法規引證與裁判真偽逐字審計器"""

    def __init__(self, statute_db_path: Optional[Path] = None):
        self.statute_db_path = statute_db_path or STATUTE_DB_PATH
        self._corpus_engine = None

    @property
    def corpus_engine(self):
        """延遲載入語料庫引擎，避免循環引用"""
        if self._corpus_engine is None:
            try:
                from tools.corpus import corpus_engine
                self._corpus_engine = corpus_engine
            except Exception:
                try:
                    from ..tools.corpus import corpus_engine
                    self._corpus_engine = corpus_engine
                except Exception as e:
                    log.warning(f"無法載入 corpus_engine: {e}")
        return self._corpus_engine

    def _get_statute_db(self) -> Optional[sqlite3.Connection]:
        if not self.statute_db_path.exists():
            return None
        return sqlite3.connect(self.statute_db_path)

    def _clean_law_name(self, raw_law: str) -> str:
        """清理法規名稱前綴（避免抓到『依據民法』、『原告主張依據民事訴訟法』）"""
        clean = re.sub(r"^.*?(?:依據|依照|按|依|引|適用|違反|引用|規定|主張|抗辯|辯稱|指摘|聲請|受|與|及|或|載|參照|見)", "", raw_law).strip()
        # 若清理後為空或過短，退回原字串的末尾 2~6 字（若以法/條例/細則/辦法結尾）
        if len(clean) < 2:
            m = re.search(r"([^\s《》、，。\d]{2,10}(?:法|條例|規則|細則|標準|辦法))$", raw_law)
            return m.group(1) if m else raw_law
        return clean

    def verify_statute_article(self, law_name: str, article_no: str) -> Tuple[bool, Optional[str]]:
        """
        驗證特定法規與條號是否存在於全國法規庫 (47,744 條文)
        回傳: (exists: bool, content: Optional[str])
        """
        target_law = self._clean_law_name(law_name)
        conn = self._get_statute_db()
        if not conn:
            return False, None
        try:
            cur = conn.cursor()
            clean_num = article_no.replace("第", "").replace("條", "").strip()
            clean_art = f"第 {clean_num} 條"

            # 1. 精準比對
            cur.execute(
                "SELECT content FROM articles WHERE law_name = ? AND article_no = ?",
                (target_law, clean_art),
            )
            row = cur.fetchone()
            if row:
                return True, row[0]

            # 2. 移除前後綴比對（例如中華民國刑法 -> 刑法）
            cur.execute(
                "SELECT content FROM articles WHERE law_name LIKE ? AND article_no = ? LIMIT 1",
                (f"%{target_law}%", clean_art),
            )
            row = cur.fetchone()
            if row:
                return True, row[0]

            # 3. 嘗試以沒有空格的條號比對
            cur.execute(
                "SELECT content FROM articles WHERE law_name LIKE ? AND article_no = ? LIMIT 1",
                (f"%{target_law}%", f"第{clean_num}條"),
            )
            row = cur.fetchone()
            if row:
                return True, row[0]

            return False, None
        finally:
            conn.close()

    def verify_precedent(
        self,
        case_id: str,
        quote: Optional[str] = None,
        allow_online_fetch: bool = True
    ) -> Dict[str, Any]:
        """
        驗證判決案號真實存在性，並可對引文進行全文逐字比對
        """
        clean_cid = re.sub(r"\s+", "", case_id)
        # 正規化案號：例如 114年度訴第5778號 -> 114年度訴字第5778號
        m = RE_JUDGMENT_ID.search(clean_cid)
        yr, ct, cno = None, "", ""
        if m:
            yr, ct, cno = m.group(1), m.group(2).replace("字", "").strip(), m.group(3)
            clean_cid = f"{yr}年度{ct}字第{cno}號"

        record = None
        if self.corpus_engine:
            # 1. 本地語料庫精準查詢
            record = self.corpus_engine.get_judgment(clean_cid)

            # 2. 本地語料庫年度與案號核心比對（防歷史字軌格式差異）
            if not record and yr and cno:
                conn = sqlite3.connect(self.corpus_engine.db_path)
                conn.row_factory = sqlite3.Row
                cur = conn.cursor()
                cur.execute(
                    "SELECT * FROM judgments WHERE year_roc = ? AND case_no = ? LIMIT 1",
                    (int(yr), str(cno))
                )
                r = cur.fetchone()
                conn.close()
                if r:
                    record = dict(r)

            # 3. 若本地無，且允許線上查證，則透過司法院在線檢索即查即存
            if not record and allow_online_fetch:
                try:
                    from ..tools.judgment import judicial_search, get_full_text
                    # 搜尋司法院
                    res_list = judicial_search.search(clean_cid, limit=2)
                    if res_list:
                        hit = res_list[0]
                        cid = hit.get("case_id") or clean_cid
                        ft_res = get_full_text(cid)
                        ft = ft_res.get("full_text")
                        if ft:
                            record = self.corpus_engine.add_judgment(
                                full_text=ft,
                                title=hit.get("title", clean_cid),
                                jid=cid,
                                source_url=hit.get("source_url", ""),
                                category="online_verified",
                            )
                except Exception as e:
                    log.warning(f"線上裁判查證異常: {e}")

        # 若查無此判決
        if not record:
            return {
                "case_id": clean_cid,
                "verified": False,
                "court": None,
                "case_subject": None,
                "main_text": None,
                "outcome_type": None,
                "status": "❌ 司法院與本機庫查無此裁判字號（高度疑似模型虛構或拼寫錯誤）",
                "quote_verified": None,
                "quote_status": None,
            }

        # 判決確實存在！
        court = record.get("court") or ""
        subject = record.get("case_subject") or ""
        main_text = record.get("main_text") or ""
        outcome = record.get("outcome_type") or ""
        full_text = record.get("full_text") or ""
        reasoning = record.get("court_reasoning") or ""

        report = {
            "case_id": record.get("case_id", clean_cid),
            "verified": True,
            "court": court,
            "case_subject": subject,
            "main_text": main_text[:200],
            "outcome_type": outcome,
            "status": f"✅ 判決真實存在 [{court}] 案由: {subject}，結果: {outcome}",
            "quote_verified": None,
            "quote_status": None,
        }

        # 若有指定引文，進行逐字比對
        if quote:
            clean_q = re.sub(r"[\s\n\r　]+", "", quote)
            clean_ft = re.sub(r"[\s\n\r　]+", "", full_text)
            clean_reason = re.sub(r"[\s\n\r　]+", "", reasoning)

            # 1. 逐字 100% 包含比對
            if clean_q in clean_ft or clean_q in clean_reason:
                report["quote_verified"] = True
                report["quote_status"] = "✅ 引文與真實判決全文 100% 逐字吻合"
                report["quote_match_ratio"] = 1.0
            else:
                # 2. 相似度比對（防微小標點或用字誤差）
                # 在理由中尋找最佳匹配子字串
                best_ratio = 0.0
                q_len = len(clean_q)
                step = max(1, q_len // 2)
                for i in range(0, max(1, len(clean_reason) - q_len + 1), step):
                    window = clean_reason[i:i + q_len]
                    ratio = difflib.SequenceMatcher(None, clean_q, window).ratio()
                    if ratio > best_ratio:
                        best_ratio = ratio

                report["quote_match_ratio"] = round(best_ratio, 2)
                if best_ratio >= 0.85:
                    report["quote_verified"] = True
                    report["quote_status"] = f"⚠️ 引文存在微幅文字潤飾（與判決相似度 {int(best_ratio*100)}%）"
                else:
                    report["quote_verified"] = False
                    report["quote_status"] = f"❌ 判決真實存在，但全文查無此引述內容（相似度僅 {int(best_ratio*100)}%，疑似斷章取義或模型幻想）"

        return report

    def verify_citations_in_text(self, text: str, allow_online_fetch: bool = True) -> Dict[str, Any]:
        """
        全面掃描分析文本中的法條與裁判引用，逐一校驗真實性與引文精確度
        """
        statute_matches = RE_STATUTE_CITATION.findall(text)
        judgment_matches = RE_JUDGMENT_ID.findall(text)

        # 抓取引號段落作為候選引文
        quotes_in_text = RE_QUOTATION.findall(text)

        # 1. 審核法條
        statutes_report = []
        for raw_law, art in set(statute_matches):
            clean_law = self._clean_law_name(raw_law)
            exists, content = self.verify_statute_article(clean_law, art)
            statutes_report.append({
                "raw_mention": raw_law,
                "law_name": clean_law,
                "article_no": art,
                "verified": exists,
                "statute_content_snippet": (content[:120] + "...") if content else None,
                "status": "✅ 條文真實存在於現行法規庫" if exists else "⚠️ 現行法規庫查無此條文（可能虛構或已廢止）",
            })

        # 2. 審核判決字號與引文
        judgments_report = []
        for year, cat, num in set(judgment_matches):
            clean_cat = cat.rstrip("字")
            full_case_id = f"{year}年度{clean_cat}字第{num}號"

            # 尋找鄰近該案號的引文（若有）
            candidate_quote = None
            # 簡化關聯：若全文中只有一兩個引文，嘗試檢驗
            if quotes_in_text:
                for q in quotes_in_text:
                    if q in text:
                        candidate_quote = q
                        break

            j_res = self.verify_precedent(full_case_id, quote=candidate_quote, allow_online_fetch=allow_online_fetch)
            judgments_report.append(j_res)

        total_statutes = len(statutes_report)
        valid_statutes = sum(1 for s in statutes_report if s["verified"])

        total_judgments = len(judgments_report)
        valid_judgments = sum(1 for j in judgments_report if j["verified"])

        total_checks = total_statutes + total_judgments
        valid_checks = valid_statutes + valid_judgments

        hallucination_risk = 0.0
        integrity_score = 100.0
        if total_checks > 0:
            hallucination_risk = round((total_checks - valid_checks) / total_checks, 2)
            integrity_score = round((valid_checks / total_checks) * 100, 1)

        return {
            "statutes_checked": total_statutes,
            "statutes_verified": valid_statutes,
            "statutes_details": statutes_report,
            "judgments_checked": total_judgments,
            "judgments_verified": valid_judgments,
            "judgments_details": judgments_report,
            "citation_integrity_score": integrity_score,
            "hallucination_risk_score": hallucination_risk,
            "is_credible": hallucination_risk <= 0.05 and (total_judgments == 0 or valid_judgments == total_judgments),
        }

    def annotate_text_with_badges(self, text: str) -> str:
        """為文本中的法條與判決引用附加視覺化驗證標籤（紅/綠）"""
        annotated = text

        # 法條標記
        for raw_law, art in set(RE_STATUTE_CITATION.findall(text)):
            clean_law = self._clean_law_name(raw_law)
            exists, _ = self.verify_statute_article(clean_law, art)
            badge = " [✅現行法]" if exists else " [⚠️法規未載/疑義]"

            # 匹配例如 《民法》第421條 或 民法第 421 條
            pat = rf"((?:《)?{re.escape(clean_law)}(?:》)?\s*第\s*{re.escape(art)}\s*條)(?!\s*\[(?:✅|⚠️))"
            annotated = re.sub(pat, rf"\1{badge}", annotated)

        # 裁判字號標記
        for yr, ct, num in set(RE_JUDGMENT_ID.findall(text)):
            clean_ct = ct.replace("字", "").strip()
            norm_id = f"{yr}年度{clean_ct}字第{num}號"
            v_res = self.verify_precedent(norm_id, allow_online_fetch=False)
            badge = " [✅判決核實]" if v_res["verified"] else " [❌查無此案號]"

            pat = rf"({yr}\s*年度?\s*{re.escape(ct)}\s*第\s*{num}\s*號)(?!\s*\[(?:✅|❌))"
            annotated = re.sub(pat, rf"\1{badge}", annotated)

        return annotated


# 全域單例
citation_verifier = CitationVerifier()
