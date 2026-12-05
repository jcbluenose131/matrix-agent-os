"""
多法域外掛介面 (Multi-Jurisdiction Architecture) (legaltech-mcp)
==========================================================

設計目的：
支援未來國際涉外案件、跨境合約（加州法、德拉瓦法、新加坡仲裁、越南法等）
透過註冊子模組方式熱插拔各國法律實體與管轄規則。
"""

from abc import ABC, abstractmethod
from typing import Dict, List, Optional, Any


class BaseJurisdiction(ABC):
    """各國/各法域適配器抽象基類"""

    @property
    @abstractmethod
    def jurisdiction_id(self) -> str:
        """法域代號 (例如 'tw', 'vn', 'us_ca', 'sg')"""
        pass

    @property
    @abstractmethod
    def display_name(self) -> str:
        """中文顯示名稱"""
        pass

    @property
    @abstractmethod
    def default_language(self) -> str:
        """官方裁判語言 (例如 'zh-TW', 'vi-VN', 'en-US')"""
        pass

    @abstractmethod
    def get_court_hierarchy(self) -> List[str]:
        """法院審級體系 (例如 一審地院 -> 二審高院 -> 三審最高法院)"""
        pass

    @abstractmethod
    def calculate_statutory_fees(self, claim_amount: float) -> Dict[str, Any]:
        """該法域之裁判規費計算規則"""
        pass

    @abstractmethod
    def resolve_choice_of_law(self, governing_law_clause: str) -> Dict[str, Any]:
        """準據法條款檢驗與管轄權衝突分析"""
        pass


class TaiwanJurisdiction(BaseJurisdiction):
    """台灣法域適配器 (預設核心 SSOT)"""

    @property
    def jurisdiction_id(self) -> str:
        return "tw"

    @property
    def display_name(self) -> str:
        return "中華民國 (台灣法域)"

    @property
    def default_language(self) -> str:
        return "zh-TW"

    def get_court_hierarchy(self) -> List[str]:
        return [
            "第一審：各地方法院 / 智慧財產及商業法院",
            "第二審：高等法院及其分院 / 智慧財產及商業法院",
            "第三審：最高法院 (法律審)",
            "憲法審查：憲法法庭 (法規範及裁判憲法審查)",
        ]

    def calculate_statutory_fees(self, claim_amount: float) -> Dict[str, Any]:
        from legaltech_mcp.fees import calculate_civil_court_fee
        return calculate_civil_court_fee(claim_amount)

    def resolve_choice_of_law(self, governing_law_clause: str) -> Dict[str, Any]:
        return {
            "is_tw_applicable": "台灣" in governing_law_clause or "中華民國" in governing_law_clause or not governing_law_clause,
            "statute_basis": "涉外民事法律適用法第 20 條、第 42 條",
            "rule": "合約約定台灣法者直接適用；若涉及專利/著作權侵權，依權利保護地法(Lex Loci Protectionis)仍受台灣專利法拘束。",
        }


class JurisdictionRegistry:
    """管理所有法域子模組之登錄器"""

    def __init__(self):
        self._registry: Dict[str, BaseJurisdiction] = {}
        self.register(TaiwanJurisdiction())

    def register(self, jurisdiction: BaseJurisdiction):
        self._registry[jurisdiction.jurisdiction_id] = jurisdiction

    def get(self, jurisdiction_id: str) -> BaseJurisdiction:
        return self._registry.get(jurisdiction_id, self._registry["tw"])

    def list_available(self) -> List[Dict[str, str]]:
        return [
            {"id": j.jurisdiction_id, "name": j.display_name, "lang": j.default_language}
            for j in self._registry.values()
        ]


# 全域單例
jurisdiction_registry = JurisdictionRegistry()
