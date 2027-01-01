# Windows 代码签名与 SmartScreen 信任成本评估

> 状态：**暂缓采纳**（评估日期 2027-01-01）  
> 关联：[RFC-0001](../audit/rfc.md) §2、§6；issue #8；发布流程见 [RELEASE.md](RELEASE.md)。

## 1. 结论

v1.0.1 阶段**不采购**代码签名证书，也不接入云签名服务；发布继续使用现有未签名 exe 与 SHA256 校验资产。原因不是签名无效，而是当前项目规模下，签名带来的信任收益尚不足以覆盖费用、资格门槛与发布链路改动，而且签名本身并不能免除首次 SmartScreen 警告。

低成本替代措施：保留现有 SHA256 发布资产；README 提示从 GitHub Releases 下载并先核对哈希；未来若满足触发条件，再按 §5 以独立 PR 接入。

## 2. 事实基础

- SmartScreen 同时参考**发布者证书信誉**与**文件哈希信誉**；未签名程序没有发布者信誉可累积，新版本从零开始。签名（OV 或 EV）在首次运行时仍可能被警告，只是显示已验证的发布者名称。[S2]
- 自 2024 年起 EV 证书不再绕过 SmartScreen 首次警告；签名身份可跨版本累积发布者信誉，但微软说明首次提示可能持续数周或数百次干净安装，且没有公开的精确阈值或手动提交消费者信誉的入口。[S1][S2]
- 当前项目发布的 exe 实测 73,678,259 B（70.26 MiB，见 audit/measurements/size.md）。
- 本地探针（非可信自签名，现有本地构建目录产物而非 v1.0.0 发布附件）：对 90,782,217 B 的 exe 追加 Authenticode 签名后为 90,783,640 B，增加 **1,423 B**；可用 `Get-AuthenticodeSignature` 识别出签名者。真实证书链与 RFC 3161 时间戳的占用未测。
- 本地无时间戳自签名 `Set-AuthenticodeSignature` 单次耗时 6,084.6 ms；只有一次样本且包含 PowerShell 提供程序初始化，不代表 Azure 或 HSM 延迟，不能当作 CI 构建时间预算。带时间戳的探针没有成功嵌入时间戳，故无有效耗时数据。

## 3. 方案对比

| 方案 | 费用（列表价，不含税/汇兑） | 有效期与续签 | CI 接入与密钥保管 | 硬件/云服务 | 对 exe 体积与构建时间影响 | 当前适用性 |
| --- | --- | --- | --- | --- | --- | --- |
| A. 不签名（现状） | 0 | 无 | 无需改动；沿用 SHA256 校验和发布 | 无 | 0 B；不增加构建步骤 | SmartScreen 可能显示“未知发布者”；每个版本从零累积；现状可接受 |
| B. Azure Artifact Signing（原 Trusted Signing）Basic | $9.99/月，约 **$119.88/年**；含每月 5,000 次签名，超出按用量计费 [S3][S4] | 短期证书每日自动续签，仅 72 小时有效；全托管生命周期 [S5] | 官方提供 GitHub Actions 集成；需 Microsoft Entra 租户、Azure 订阅、注册资源提供者、身份验证、证书配置与 Certificate Profile Signer RBAC [S6]；签名服务调用需认证，具体采用 OIDC 还是服务主体凭据需 PoC 确认 | 不需硬件令牌；签名密钥位于 FIPS 140-3 Level 3 认证的托管 HSM [S7] | 追加 Authenticode 块（本地自签名实测 +1,423 B 量级）；CI 增加云签名与外部时间戳网络调用，**本仓库未实测耗时** | 运维最轻且便宜；但 Public Trust 的组织资格限于美国、加拿大、欧盟、英国、澳大利亚、新西兰、日本、韩国、新加坡、瑞士、挪威、以色列，个人仅美国/加拿大 [S8]；中国大陆主体不在列，作者/实体资格待确认；身份验证需 1–30 个工作日 [S8]。服务名称与条款仍在演进（Learn 索引标注 public preview），采购前需复核 |
| C. 传统 OV 或 EV 证书 + 云 HSM / 硬件令牌 | Sectigo 官方起价 **$536.25/年**（5 年方案）[S9]；DigiCert 需询价 [S10] | CA/B 规则下证书最长 459 天；多年方案每年签发新证书并配新令牌 [S9]；DigiCert 为 12 个月自动续订订阅 [S10] | 用 SignTool 或证书厂商云签名服务接入；硬件令牌通常需要自托管 runner/USB 或额外签名网关；云 HSM 需保管访问凭据与角色 | OV/EV 私钥要求 FIPS 合规硬件；厂商支持自有/云 HSM（如 Luna、YubiKey、Google Cloud KMS、Fortanix、YubiHSM2、nShield）[S9] 或令牌/云 HSM [S10] | 同为追加 Authenticode 块，实际大小随证书链/时间戳变化，未实测；CI 增加签名与时间戳调用，未实测 | 无 Azure 地区资格限制，但年度成本至少约 4.5 倍、硬件/云 HSM 与轮换运维更重；同样不能绕过首次 SmartScreen 警告。适合企业采购或驱动签名需求 |

注：Azure 基础月费来自微软官方页面（“起价 $9.99/月”）[S3]；5,000 次/月配额来自 Azure 官方定价页 [S4]。第三方页面曾列出 Premium 与超量单价，本决策不依赖它们。上表 CI 耗时一栏均为未测，不应作为工期承诺。

## 4. 决策与理由

**采纳方案 A（暂缓采购），现在不接入任何签名服务。**

1. **信任收益有限**：OV/EV/Azure 签名都不会让新发布立即免除所有 SmartScreen 警告；当前版本下载量与用户分布未显示已形成需要企业身份背书支持的规模。
2. **费用与运维不匹配当前阶段**：传统 OV/EV 至少 $536.25/年，外加 HSM/runner 与年度轮换；Azure Basic 仅约 $119.88/年且无需硬件，但需要 Azure/Entra 账号与身份验证，中国大陆主体当前不在 Public Trust 组织地区列表内，不能直接落地。
3. **发布链路应保持小而稳**：v1.0.1 的目标是修复正确性缺陷，不引入云凭据、RBAC、时间戳与签名失败处置分支；这些适合在独立 PR 中完整验证。
4. **可先做无成本改进**：README 明确“当前未签名”与 SHA256 核对步骤；发布说明保留校验和；继续禁止 UPX 以降低杀软误报。

## 5. 重新评估的触发条件

满足下列任一条件即重开评估，并先确认有可用预算与合格签名主体：

1. **用户警告/误报**：任意连续 30 天内，收到至少 3 个独立的 SmartScreen 下载警告或杀毒软件误报投诉（issue/Release 评论/私信均可计数），且确认与未签名有关。
2. **下载规模**：任一版本发布后 90 天内 GitHub Release 资产下载量达到 1,000 次，或维护者因未签名分发每周投入超过 1 小时支持时间。
3. **商业/分发硬要求**：至少 1 个企业客户、合同或商店/软件目录明确要求提供已签名 exe。
4. **资格或成本变化**：出现合格的中国大陆可用云签名服务，或有免费且条款可接受的 OSS 签名渠道，或 Azure 资格覆盖项目实体。

## 6. 未来采纳时的改动范围

以独立 PR 实施，至少包含：

- **发布工作流**：在 PyInstaller 产物生成后、发布前执行签名与外部时间戳；签名后重新生成 exe 校验和；用 `Get-AuthenticodeSignature` 断言状态为 `Valid` 且存在时间戳。签名失败时**阻止发布**，不静默发布未签名包。Azure 路线经官方 GitHub Actions 集成与最小权限的短期凭据；OV/EV 路线使用云 HSM，不把长期私钥或硬件令牌密码写入仓库。
- **文档**：更新 [RELEASE.md](RELEASE.md) 的作业步骤、所需 Secrets/权限、密钥轮换与吊销流程；更新 README 下载说明（从“未签名+校验哈希”改为签名验证方法）；更新 CHANGELOG。
- **验证**：在标签前用分支手动触发发布流程，核对 Release 附件的签名、时间戳、SHA256 以及 SmartScreen 实际表现；记录一次真实云端签名/时间戳耗时与 exe 体积变化，替换本文件中的未测项。

## 7. 参考来源

- [S1] Microsoft Learn, *Distribution feature status*: <https://learn.microsoft.com/en-us/windows/apps/package-and-deploy/distribution-feature-status>
- [S2] Microsoft Learn, *SmartScreen reputation*: <https://learn.microsoft.com/en-us/windows/apps/package-and-deploy/smartscreen-reputation>
- [S3] Microsoft Azure, *Artifact Signing pricing*: <https://azure.microsoft.com/en-au/pricing/details/artifact-signing/>
- [S4] Microsoft Azure, *Artifact Signing pricing（配额）*: <https://azure.microsoft.com/en-us/pricing/details/artifact-signing/>
- [S5] Microsoft Learn, *Certificate management*: <https://learn.microsoft.com/en-us/azure/artifact-signing/concept-certificate-management>
- [S6] Microsoft Learn, *Signing integrations*: <https://learn.microsoft.com/en-us/azure/artifact-signing/how-to-signing-integrations>
- [S7] Microsoft Learn, *Artifact Signing overview*: <https://learn.microsoft.com/en-us/azure/artifact-signing/overview>
- [S8] Microsoft Learn, *Artifact Signing quickstart*: <https://learn.microsoft.com/en-us/azure/artifact-signing/quickstart>
- [S9] Sectigo, *Code Signing Certificates*: <https://www.sectigo.com/ssl-certificates-tls/code-signing>
- [S10] DigiCert, *Code signing certificates*: <https://www.digicert.com/signing/code-signing-certificates>

外部价格与资格条款会变化，采购前以官方页面为准。