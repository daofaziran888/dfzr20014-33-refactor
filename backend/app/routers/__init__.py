"""业务路由汇总：合同依据/结算出账专用路由先于通用资源路由注册。"""
from app.routers import contract as contract_router
from app.routers import resource
from app.routers import settlement as settlement_router

ROUTERS = [contract_router, settlement_router, resource]
