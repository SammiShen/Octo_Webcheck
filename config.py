"""Octo Webcheck 的项目级配置。"""

from site_registry import (
    GOVERNMENT_PROCUREMENT_BLACKLIST,
    SERIOUS_DISHONEST_ENTITIES,
)


# 当前启用两个已实现的信用中国查询事项；失信被执行人仍复用现有执行网。
CREDIT_CHINA_CONFIG = {
    "enabled": True,
    "checks": [
        SERIOUS_DISHONEST_ENTITIES,
        GOVERNMENT_PROCUREMENT_BLACKLIST,
        # "dishonest_judgment_debtors",
    ],
}
