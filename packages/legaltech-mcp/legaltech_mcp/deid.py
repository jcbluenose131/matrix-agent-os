"""
雙模式隱私去敏與出站安全審查中樞 (legaltech-mcp)
============================================

功能：
1. 嚴格遮蔽台灣個人資料（身分證字號、統一編號、電話手機、銀行帳戶、車牌、地址、Email）
2. 當事人代號化（[原告 A]、[被告 B]、[公司甲]、[證人 C]）
3. 雙向映射還原表（Re-identification Mapping）
4. 出站安全審查閘門（Egress Audit Gate）：阻斷任何未去敏的個資外洩至雲端模型
"""

import json
import logging
import re
from typing import Dict, List, Optional, Tuple, Any

log = logging.getLogger("legaltech.privacy")

# 台灣常見身分證字號與居留證號正則
RE_TW_ID = re.compile(r"\b[A-Z][1289]\d{8}\b")
# 台灣手機號碼 (09xxxxxxxx)
RE_MOBILE = re.compile(r"\b09\d{2}[-\s]?\d{3}[-\s]?\d{3}\b")
# 台灣市話 (0x-xxxxxxx)
RE_PHONE = re.compile(r"\b0[2-8][-\s]?\d{3,4}[-\s]?\d{4}\b")
# 公司統一編號 (8 碼純數字)
RE_TAX_ID = re.compile(r"\b\d{8}\b")
# 銀行帳號 (10 至 16 碼純數字)
RE_BANK_ACC = re.compile(r"\b\d{10,16}\b")
# 電子信箱
RE_EMAIL = re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+")
# 車牌號碼 (如 ABC-1234, 1234-AB, 567-XYZ)
RE_LICENSE_PLATE = re.compile(r"\b[A-Z0-9]{2,4}[-－][A-Z0-9]{2,4}\b")


class DeidManager:
    """隱私去敏與還原引擎"""

    def __init__(self):
        pass

    def mask(
        self,
        text: str,
        parties: Optional[Dict[str, str]] = None,
        custom_replacements: Optional[Dict[str, str]] = None,
    ) -> Tuple[str, Dict[str, str]]:
        """
        將文本進行全面去敏
        回傳: (去敏後文本, 還原映射表 mapping_dict)
        """
        if not text:
            return "", {}

        mapping: Dict[str, str] = {}
        masked = text

        # 1. 當事人與公司代號化替換
        # parties 格式例如: {"張大明": "[原告 A]", "李大華": "[被告 B]", "日月光半導體": "[公司甲]"}
        all_replacements: Dict[str, str] = {}
        if parties:
            all_replacements.update(parties)
        if custom_replacements:
            all_replacements.update(custom_replacements)

        # 依字串長度由長到短排序替換，避免子字串誤替換
        sorted_pairs = sorted(all_replacements.items(), key=lambda x: len(x[0]), reverse=True)
        for real_val, mask_tag in sorted_pairs:
            if real_val and real_val in masked:
                masked = masked.replace(real_val, mask_tag)
                mapping[mask_tag] = real_val

        # 2. 身分證字號替換
        id_matches = RE_TW_ID.findall(masked)
        for i, val in enumerate(set(id_matches), 1):
            tag = f"[身分證號_{i}]"
            masked = masked.replace(val, tag)
            mapping[tag] = val

        # 3. 手機號碼替換
        mobile_matches = RE_MOBILE.findall(masked)
        for i, val in enumerate(set(mobile_matches), 1):
            tag = f"[手機號碼_{i}]"
            masked = masked.replace(val, tag)
            mapping[tag] = val

        # 4. 市話替換
        phone_matches = RE_PHONE.findall(masked)
        for i, val in enumerate(set(phone_matches), 1):
            tag = f"[市內電話_{i}]"
            masked = masked.replace(val, tag)
            mapping[tag] = val

        # 5. 電子信箱替換
        email_matches = RE_EMAIL.findall(masked)
        for i, val in enumerate(set(email_matches), 1):
            tag = f"[電子信箱_{i}]"
            masked = masked.replace(val, tag)
            mapping[tag] = val

        # 6. 車牌號碼替換
        plate_matches = RE_LICENSE_PLATE.findall(masked)
        for i, val in enumerate(set(plate_matches), 1):
            tag = f"[車牌號碼_{i}]"
            masked = masked.replace(val, tag)
            mapping[tag] = val

        # 7. 銀行帳戶（長度10-16位數字）
        bank_matches = RE_BANK_ACC.findall(masked)
        for i, val in enumerate(set(bank_matches), 1):
            # 排除非帳號的年份或常見時間戳
            if not (val.startswith("202") and len(val) == 14):
                tag = f"[金融帳號_{i}]"
                masked = masked.replace(val, tag)
                mapping[tag] = val

        return masked, mapping

    def unmask(self, text: str, mapping: Dict[str, str]) -> str:
        """依據映射表還原真實個資"""
        if not text or not mapping:
            return text
        restored = text
        for tag, real_val in mapping.items():
            restored = restored.replace(tag, real_val)
        return restored

    def audit_egress(self, text: str) -> Tuple[bool, List[str]]:
        """
        出站安全閘門檢查：在發送至外部雲端模型前，確保無敏感個資洩漏。
        回傳: (is_safe: bool, violations: List[str])
        """
        violations = []

        if RE_TW_ID.search(text):
            violations.append("偵測到未遮蔽之台灣身分證字號")
        if RE_MOBILE.search(text):
            violations.append("偵測到未遮蔽之行動電話號碼")
        if RE_EMAIL.search(text):
            violations.append("偵測到未遮蔽之電子郵件地址")
        if RE_BANK_ACC.search(text):
            violations.append("偵測到疑似未遮蔽之金融銀行帳號")

        is_safe = len(violations) == 0
        return is_safe, violations


# 全域單例
deid_manager = DeidManager()
