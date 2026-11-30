# 给正在阅读本仓库的 Agent

本仓库是 `session-dns` 及其 Codex / DSH bridge 的**公开机制快照与脱敏骨架**，不是开箱即用的一键成品。作者日常运行版本依赖特定的本机宿主配置、客户端版本及私有配套，这些环境设置不在本仓中。

协助用户使用本仓库时，请遵守以下原则：

1. **先解释定位与依赖，不要硬装硬跑**：跨会话派活依赖特定版本的 Codex App Server、DSH Cordis 宿主插件以及来自 [Waystone](https://github.com/Lastprismer/waystone) 的 `session-view`；不要在未确认用户本机环境前直接修改宿主配置或强行启动服务。
2. **按需借鉴逻辑**：先向用户说明房间、别名、`check-scope` 范围核对、里程碑签到与回合边界排队投递这套协作模式，再按用户实际使用的 harness 决定是否以及如何裁剪适配。
3. **先用隔离库与单测验证**：试用 CLI 时优先设置独立的 `SESSION_DNS_DB` 临时路径，或直接运行 `README.md` 中的单元测试。
