"""
跨法典權級優先性與法條競合解析引擎 (Conflict & Precedence Resolver) (legaltech-mcp)
=============================================================================

法理規則：
1. 法階體系 (Hierarchy of Norms)：憲法 > 國際條約/協定 > 特別實體法 > 普通實體法 > 行政規程
2. 競合原則：
   - 特別法優於普通法 (Lex specialis derogat legi generali)：如 專利法/勞基法 > 民法
   - 專屬程序法先行：如 智慧財產案件審理法/勞動事件法 > 民事訴訟法
   - 請求權競合理論：允許競合主張或請求權自由選擇（如專利侵權第96條與民法184條、營業秘密法第12條複合請求）
3. 涉外民事與跨國管轄 (Conflict of Laws & Jurisdiction)：
   - 涉外民事法律適用法第 20 條（當事人合意準據法）
   - 第 42 條（智慧財產權侵害依權利保護地法）
   - 外掛子模組擴充插槽 (Jurisdiction Adapter Registry)
"""

import logging
from enum import IntEnum
from typing import Dict, List, Optional, Tuple, Any

log = logging.getLogger("legaltech.conflict")


class LegalLevel(IntEnum):
    """法規位階與權級等級"""
    CONSTITUTION = 1           # 憲法、憲法法庭判決
    TREATY_INTERNATIONAL = 2   # 國際公約、涉外條約 (TRIPS, Paris Convention)
    SPECIAL_STATUTE = 3        # 特別實體法 (專利法, 營業秘密法, 勞動基準法, 公平交易法)
    SPECIAL_PROCEDURE = 4      # 專屬程序法 (智慧財產案件審理法, 勞動事件法, 提審法)
    GENERAL_PROCEDURE = 5      # 普通程序法 (民事訴訟法, 刑事訴訟法)
    GENERAL_STATUTE = 6        # 普通實體法 (民法總則/債編/物權, 刑法)
    REGULATION = 7             # 行政規程、審查基準 (專利審查基準, 鑑定要點)


# 台灣現行主要法律權級位階表
STATUTE_HIERARCHY_MAP: Dict[str, LegalLevel] = {
    "中華民國憲法": LegalLevel.CONSTITUTION,
    "憲法訴訟法": LegalLevel.CONSTITUTION,
    "專利法": LegalLevel.SPECIAL_STATUTE,
    "營業秘密法": LegalLevel.SPECIAL_STATUTE,
    "商標法": LegalLevel.SPECIAL_STATUTE,
    "著作權法": LegalLevel.SPECIAL_STATUTE,
    "公平交易法": LegalLevel.SPECIAL_STATUTE,
    "國家安全法": LegalLevel.SPECIAL_STATUTE,
    "勞動基準法": LegalLevel.SPECIAL_STATUTE,
    "勞工退休金條例": LegalLevel.SPECIAL_STATUTE,
    "性別平等工作法": LegalLevel.SPECIAL_STATUTE,
    "消費者保護法": LegalLevel.SPECIAL_STATUTE,
    "公司法": LegalLevel.SPECIAL_STATUTE,
    "證券交易法": LegalLevel.SPECIAL_STATUTE,
    "智慧財產案件審理法": LegalLevel.SPECIAL_PROCEDURE,
    "勞動事件法": LegalLevel.SPECIAL_PROCEDURE,
    "提審法": LegalLevel.SPECIAL_PROCEDURE,
    "民事訴訟法": LegalLevel.GENERAL_PROCEDURE,
    "刑事訴訟法": LegalLevel.GENERAL_PROCEDURE,
    "民法": LegalLevel.GENERAL_STATUTE,
    "中華民國刑法": LegalLevel.GENERAL_STATUTE,
    "涉外民事法律適用法": LegalLevel.SPECIAL_STATUTE,
}


class ConflictResolver:
    """法條競合與跨法域解析中樞"""

    def resolve_precedence(self, involved_laws: List[str]) -> List[Dict[str, Any]]:
        """
        針對涉及之多部法典，解析其適用優先權階層 (Precedence Order)
        """
        resolved = []
        for law in involved_laws:
            clean_name = law.strip().replace("《", "").replace("》", "")
            level = STATUTE_HIERARCHY_MAP.get(clean_name, LegalLevel.GENERAL_STATUTE)
            precedence_desc = ""
            if level == LegalLevel.SPECIAL_STATUTE:
                precedence_desc = "特別實體法：優先於民法/刑法等普通法適用（特別法優於普通法原則）"
            elif level == LegalLevel.SPECIAL_PROCEDURE:
                precedence_desc = "專屬程序法：程序行為（舉證/保全/調解）優先於民訴/刑訴適用"
            elif level == LegalLevel.GENERAL_STATUTE:
                precedence_desc = "普通實體法：於特別法無明文規定時，作為基礎法理補充適用"
            elif level == LegalLevel.GENERAL_PROCEDURE:
                precedence_desc = "普通程序法：專屬程序法未規範時準用之"

            resolved.append({
                "law_name": clean_name,
                "hierarchy_level": int(level),
                "level_name": level.name,
                "precedence_rule": precedence_desc,
            })

        # 依位階等級數字由小到大排序 (數字越小權級越優先)
        resolved.sort(key=lambda x: x["hierarchy_level"])
        return resolved

    def analyze_cross_domain_concurrence(
        self,
        domain: str,
        case_facts: str,
        contract_governing_law: Optional[str] = None,
        contract_jurisdiction: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        深度解析高科技專利/跨國合約之跨法典競合與涉外管轄
        """
        findings = []
        is_cross_border = bool(contract_governing_law or contract_jurisdiction or "國外" in case_facts or "境外" in case_facts or "美國" in case_facts or "越南" in case_facts)

        # 1. 高科技專利與營業秘密之競合分析
        if "專利" in domain or "專利" in case_facts:
            findings.append({
                "type": "專利 vs 營業秘密 vs 公平交易法 (高科技競合)",
                "statutes": ["專利法", "營業秘密法", "公平交易法", "智慧財產案件審理法"],
                "principle": "專利權排除侵害 (專利法第96條) 與 營業秘密侵害 (營業秘密法第12條) 具請求權競合關係。",
                "strategic_guidance": [
                    "公開技術特徵主張專利侵權；未公開之製程細節、原始碼或製造成本主張營業秘密侵害（民刑並行）。",
                    "專利法損害賠償 (第97條) 採差額說/所得利益說；營業秘密法 (第13條) 於故意侵害時得請求三倍以下之懲罰性賠償金！",
                    "若涉及專利權人濫用標準必要專利 (SEP) 拒絕以 FRAND 條款授權，被告得反訴公平交易法第 25 條抗辯權利濫用。",
                    "程序上專屬由『智慧財產及商業法院』管轄 (智商法第 9 條)，排除普通地方法院管轄。",
                ]
            })

        # 2. 勞動契約 vs 民法僱傭/委任之競合分析
        if "勞" in domain or "加班" in case_facts or "解僱" in case_facts:
            findings.append({
                "type": "勞基法/勞動事件法 vs 民法僱傭 (勞動競合)",
                "statutes": ["勞動基準法", "勞動事件法", "民法"],
                "principle": "勞動基準法為民法僱傭之強制特別法。雇主不得以勞動契約書任意約定排除勞基法之最低基準 (勞基法第1條第2項無效)。",
                "strategic_guidance": [
                    "舉證責任強制倒置：勞動事件法第 37/38 條（出勤打卡推定出勤、受領給付推定工資）優先於民訴第 277 條普通舉證責任！",
                    "合約約定之違約金或自願放棄加班費條款，違反勞基法強制規定者自始無效。",
                ]
            })

        # 3. 跨國合約與涉外準據法/管轄分析
        conflict_of_laws_analysis = {}
        if is_cross_border:
            conflict_of_laws_analysis = {
                "governing_law_clause": contract_governing_law or "合約未特別約定 (回歸涉外民事法律適用法)",
                "jurisdiction_clause": contract_jurisdiction or "合約未特別約定 (回歸民事訴訟法或侵權行為地法院)",
                "conflict_rules": [
                    "依《涉外民事法律適用法》第 20 條：法律行為發生債之關係者，其成立及效力，依『當事人意思所合意定其應適用之法律』。",
                    "依《涉外民事法律適用法》第 42 條：以智慧財產權為標的之侵權行為，依『權利標的保護地之法律』(Lex Loci Protectionis)。即便合約約定外國法，在台灣境內實施之專利侵權仍受台灣專利法拘束！",
                    "管轄法院若約定外國法院或國際仲裁機構 (ICC/SIAC)，需檢視民事訴訟法合意管轄要件與公共秩序善良風俗條款。",
                ],
                "submodule_slot": "可無縫外掛新設各國子模組 (例如: vn_legal 越南法、us_patent 美國專利法、intl_arbitration 國際仲裁)"
            }

        return {
            "has_cross_domain_concurrence": len(findings) > 0,
            "concurrence_findings": findings,
            "is_cross_border": is_cross_border,
            "conflict_of_laws": conflict_of_laws_analysis,
        }


# 全域單例
conflict_resolver = ConflictResolver()
