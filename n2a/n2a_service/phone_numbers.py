"""Shared destination validation for the real phone transport."""
import re
from .npcs import fictional_number


def hong_kong_number(value):
    if not isinstance(value, str) or re.search(r'[^\d\s()+-]',value):
        raise ValueError('请输入香港电话号码。')
    digits=re.sub(r'[\s()+-]','',value)
    if re.fullmatch(r'[2-9]\d{7}',digits):digits='852'+digits
    if not re.fullmatch(r'852[2-9]\d{7}',digits):
        raise ValueError('真实通话请输入 +852 和 8 位香港号码。')
    if fictional_number(digits):raise ValueError('八位相同数字为 NPC 虚拟号码。')
    return '+'+digits
