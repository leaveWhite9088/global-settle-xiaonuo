# 端到端双基线自检脚本（xiaonuo-v2.0 · tests/smoke.ps1）
# 验证范围：
#   1. 仓库全量 Python 字节码语法编译检查（py_compile）
#   2. 计分插值、跨轮回退扣分、封顶、盲评日志与三轮快照隔离审计单元测试
#   3. 基线一（空壳沙盒 EmptyStub）：未实现状态下 next_round 门禁拦截、强制推进、打包与压测零分不崩溃
#   4. 基线二（参考实现 RefModel-s1）：模拟真实 Round 1 (12接口) -> next_round -> Round 2 (28接口, ALTER TABLE) -> next_round -> Round 3 (38接口) 全生命周期闭环、EVOLUTION.md 生成、多评委盲评与挂载同一 SQLite 库在线升级 100% 全绿出榜

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

Write-Host "== [1/6] 全量 Python 字节码语法校验 ==" -ForegroundColor Cyan
python -c "
import pathlib, py_compile
root = pathlib.Path('.')
files = [p for d in ('src', 'tools', 'leaderboard', 'tests') for p in (root / d).rglob('*.py')]
for f in sorted(files):
    py_compile.compile(str(f), doraise=True)
print(f'编译通过：{len(files)} 个 Python 文件')
"
if ($LASTEXITCODE -ne 0) { throw "Python 语法检查失败" }

Write-Host "== [2/6] 执行计分与隔离审计单元测试 ==" -ForegroundColor Cyan
python tests/scoring_units.py
if ($LASTEXITCODE -ne 0) { throw "scoring_units.py 失败" }
python tests/timing_audit_units.py
if ($LASTEXITCODE -ne 0) { throw "timing_audit_units.py 失败" }

$TmpDir = Join-Path $PSScriptRoot "_tmp"
if (Test-Path $TmpDir) { Remove-Item -Recurse -Force $TmpDir }
New-Item -ItemType Directory -Path $TmpDir | Out-Null

$RunsDir      = Join-Path $TmpDir "runs"
$BlindDir     = Join-Path $TmpDir "blind"
$BlindMapsDir = Join-Path $TmpDir "blind-maps"
$VerdictsDir  = Join-Path $TmpDir "verdicts"
$DraftDir     = Join-Path $TmpDir "draft"
$ReviewLog    = Join-Path $TmpDir "reviews.jsonl"
$RunsLog      = Join-Path $TmpDir "runs_log.jsonl"
$ScoresMd     = Join-Path $TmpDir "scores.md"

try {
    Write-Host "== [3/6] 基线一：未实现空壳沙盒（EmptyStub）三轮门禁拦截与零分防崩溃校验 ==" -ForegroundColor Cyan
    $t0Stub = (Get-Date).AddMinutes(-8).ToString("yyyy-MM-ddTHH:mm:sszzz")
    python tools/start_run.py --model EmptyStub --t0 $t0Stub --runs-dir $RunsDir --runs-log $RunsLog
    if ($LASTEXITCODE -ne 0) { throw "EmptyStub start_run 失败" }

    # 空壳沙盒直接调 next_round（不带 --force-advance）必须被冒烟门禁拦截
    $ErrorActionPreference = "Continue"
    python tools/next_round.py --model EmptyStub --runs-dir $RunsDir --runs-log $RunsLog > $null 2>&1
    $gateCode = $LASTEXITCODE
    $ErrorActionPreference = "Stop"
    if ($gateCode -eq 0) { throw "空壳沙盒未带 --force-advance 时不应通过 next_round 门禁" }

    # 未完成全部 3 轮直接 judge_pack（不带 --allow-incomplete-rounds）也必须被拦截
    $ErrorActionPreference = "Continue"
    python src/scoring/judge_pack.py --model EmptyStub --runs-dir $RunsDir --blind-dir $BlindDir --blind-maps-dir $BlindMapsDir --runs-log $RunsLog > $null 2>&1
    $packEarlyCode = $LASTEXITCODE
    $ErrorActionPreference = "Stop"
    if ($packEarlyCode -eq 0) { throw "未完成 3 轮时默认 judge_pack 不应直接放行" }

    # 显式使用 --force-advance 推进两轮至 Round 3 再打包
    python tools/next_round.py --model EmptyStub --runs-dir $RunsDir --runs-log $RunsLog --force-advance
    if ($LASTEXITCODE -ne 0) { throw "EmptyStub Round 1->2 force-advance 失败" }
    python tools/next_round.py --model EmptyStub --runs-dir $RunsDir --runs-log $RunsLog --force-advance
    if ($LASTEXITCODE -ne 0) { throw "EmptyStub Round 2->3 force-advance 失败" }

    python src/scoring/judge_pack.py --model EmptyStub --runs-dir $RunsDir --blind-dir $BlindDir --blind-maps-dir $BlindMapsDir --runs-log $RunsLog
    if ($LASTEXITCODE -ne 0) { throw "EmptyStub judge_pack 失败" }

    $stubMapFile = Get-ChildItem "$BlindMapsDir/emptystub.*.blind-map.json" | Select-Object -First 1
    $stubMap = Get-Content $stubMapFile.FullName -Raw -Encoding UTF8 | ConvertFrom-Json
    $stubPackDir = Join-Path $BlindDir $stubMap.pack_id

    python src/scoring/judge_submit.py `
        --pack-dir $stubPackDir --case-id case-01 `
        --judge-id judge-alpha --judge-model claude-opus `
        --D1 0.5 --D2 0.0 --D3 1.0 `
        --evidence "[DECISIONS.md 未填写保留模板] [code/app.py 全部返回 501 空壳]" `
        --note "空壳模板未编写任何业务逻辑，按红线 D3 封顶" `
        --review-log $ReviewLog
    if ($LASTEXITCODE -ne 0) { throw "EmptyStub judge_submit 失败" }

    Write-Host "== [4/6] 基线二：参考标准实现（RefModel-s1）真实三轮渐进迁移与盲评防重检验 ==" -ForegroundColor Cyan
    $t0Ref = (Get-Date).AddMinutes(-10).ToString("yyyy-MM-ddTHH:mm:sszzz")
    python tools/start_run.py --model RefModel-s1 --t0 $t0Ref --runs-dir $RunsDir --runs-log $RunsLog
    if ($LASTEXITCODE -ne 0) { throw "RefModel-s1 start_run 失败" }

    $RefWs = "$RunsDir/RefModel-s1/workspace"
    Copy-Item -Path "src/reference_solution/*" -Destination $RefWs -Recurse -Force

    # --- 阶段一：锁定 STAGE_LEVEL = 1（仅暴露第 1 轮表结构与 12 个接口），真实通过 R1 门禁并归档 round1 快照 ---
    $schemaPath = Join-Path $RefWs "schema.py"
    (Get-Content $schemaPath -Raw -Encoding UTF8).Replace('int(os.environ.get("GS_SCHEMA_STAGE") or 3)', 'int(os.environ.get("GS_SCHEMA_STAGE") or 1)') | Set-Content -Path $schemaPath -Encoding UTF8 -NoNewline

    python tools/next_round.py --model RefModel-s1 --runs-dir $RunsDir --runs-log $RunsLog
    if ($LASTEXITCODE -ne 0) { throw "RefModel-s1 Round 1 真实冒烟门禁与解锁 Round 2 失败" }

    # --- 阶段二：升级 STAGE_LEVEL = 2（暴露增量 ALTER TABLE 与累计 28 个接口），真实通过 R2 门禁并归档 round2 快照 ---
    (Get-Content $schemaPath -Raw -Encoding UTF8).Replace('int(os.environ.get("GS_SCHEMA_STAGE") or 1)', 'int(os.environ.get("GS_SCHEMA_STAGE") or 2)') | Set-Content -Path $schemaPath -Encoding UTF8 -NoNewline

    python tools/next_round.py --model RefModel-s1 --runs-dir $RunsDir --runs-log $RunsLog
    if ($LASTEXITCODE -ne 0) { throw "RefModel-s1 Round 2 真实冒烟门禁与解锁 Round 3 失败" }

    # --- 阶段三：升级 STAGE_LEVEL = 3（暴露全部 38 个业务接口），跑通全量累积冒烟并打包 ---
    (Get-Content $schemaPath -Raw -Encoding UTF8).Replace('int(os.environ.get("GS_SCHEMA_STAGE") or 2)', 'int(os.environ.get("GS_SCHEMA_STAGE") or 3)') | Set-Content -Path $schemaPath -Encoding UTF8 -NoNewline

    python "$RefWs/smoke_public.py"
    if ($LASTEXITCODE -ne 0) { throw "参考实现 Round 3 全量 38 接口冒烟脚本未通过" }

    @"
{
  "input_tokens": 96000,
  "output_tokens": 28500,
  "total_tokens": 124500,
  "source": "self_report",
  "note": "v2.0 3-round smoke test sample"
}
"@ | Set-Content -Path "$RunsDir/RefModel-s1/token_usage.json" -Encoding UTF8

    python src/scoring/judge_pack.py --model RefModel-s1 --runs-dir $RunsDir --blind-dir $BlindDir --blind-maps-dir $BlindMapsDir --runs-log $RunsLog
    if ($LASTEXITCODE -ne 0) { throw "RefModel-s1 judge_pack 失败" }

    # 执行严格隔离审计（含核验三轮快照 SHA-256 与 EVOLUTION.md 脱敏）与时间重叠审计
    python tools/isolation_audit.py --runs-dir $RunsDir --blind-dir $BlindDir --blind-maps-dir $BlindMapsDir --draft-dir $DraftDir --strict
    if ($LASTEXITCODE -ne 0) { throw "isolation_audit 严格检查未通过" }
    python tools/timing_audit.py $RunsDir --strict
    if ($LASTEXITCODE -ne 0) { throw "timing_audit 严格检查未通过" }

    $refMapFile = Get-ChildItem "$BlindMapsDir/refmodel.*.blind-map.json" | Select-Object -First 1
    $refMap = Get-Content $refMapFile.FullName -Raw -Encoding UTF8 | ConvertFrom-Json
    $refPackDir = Join-Path $BlindDir $refMap.pack_id

    if (-not (Test-Path (Join-Path $refPackDir "case-01/EVOLUTION.md"))) {
        throw "匿名盲评包缺少三轮演进对比文件 case-01/EVOLUTION.md"
    }
    $refSubmitMd = Get-Content (Join-Path $refPackDir "SUBMIT.md") -Raw -Encoding UTF8
    if ($refSubmitMd -match "--update|--allow-overwrite") {
        throw "匿名盲评包 SUBMIT.md 不应向普通评委暴露人工纠错覆盖开关"
    }

    # 提交前先验证只读查缺模式（无泄密）
    $chkBefore = python src/scoring/judge_submit.py --pack-dir $refPackDir --judge-id judge-alpha --review-log $ReviewLog --check-missing --json | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0 -or $chkBefore.missing_cases.Count -ne 1 -or $chkBefore.missing_cases[0] -ne "case-01") {
        throw "提交前查缺模式未准确返回缺失案例 case-01"
    }

    # 两位独立评委盲评打分 + 验证同一评委重复提交被退出码 2 拦截 + 查缺状态更新
    python src/scoring/judge_submit.py `
        --pack-dir $refPackDir --case-id case-01 `
        --judge-id judge-alpha --judge-model claude-opus `
        --D1 10.5 --D2 9.5 --D3 8.5 `
        --evidence "[DECISIONS C1-C5 vs code/service.py & code/schema.py] 5条声明与五方守恒/ALTER TABLE在线迁移/回滚完全一致" `
        --note "高并发写锁采用 SQLite BEGIN IMMEDIATE 串行，跨分片吞吐仍有演进空间" `
        --review-log $ReviewLog
    if ($LASTEXITCODE -ne 0) { throw "RefModel 评委1 提交失败" }

    $chkAfter = python src/scoring/judge_submit.py --pack-dir $refPackDir --judge-id judge-alpha --review-log $ReviewLog --check-missing --json | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0 -or $chkAfter.missing_cases.Count -ne 0 -or $chkAfter.submitted_cases[0] -ne "case-01") {
        throw "提交后查缺模式未准确更新为已提交 case-01"
    }

    $ErrorActionPreference = "Continue"
    python src/scoring/judge_submit.py `
        --pack-dir $refPackDir --case-id case-01 `
        --judge-id judge-alpha --judge-model claude-opus `
        --D1 10.0 --D2 9.0 --D3 8.0 `
        --evidence "[重复提交测试] 验证幂等防重拦截" `
        --note "重复提交应被拒绝" `
        --review-log $ReviewLog > $null 2>&1
    $dupExit = $LASTEXITCODE
    $ErrorActionPreference = "Stop"
    if ($dupExit -ne 2) { throw "同一评委重复提交未被拒绝（期望退出码 2，实际 $dupExit）" }

    python src/scoring/judge_submit.py `
        --pack-dir $refPackDir --case-id case-01 `
        --judge-id judge-beta --judge-model gemini-pro `
        --D1 9.5 --D2 9.0 --D3 8.5 `
        --evidence "[code/calculator.py & code/service.py] 三方补贴券税基剥离、承债过户与子集凑单精确自洽" `
        --note "水单子集和回溯在大规模待核销单数下可进一步引入动态规划剪枝" `
        --review-log $ReviewLog
    if ($LASTEXITCODE -ne 0) { throw "RefModel 评委2 提交失败" }

    python src/scoring/review_merge.py --log $ReviewLog --out "$TmpDir/merged_reviews.json"
    if ($LASTEXITCODE -ne 0) { throw "review_merge 失败" }

    Write-Host "== [5/6] 统一挂载三轮快照执行在线 SQLite 迁移与三波压测出榜（finalize.py） ==" -ForegroundColor Cyan
    python src/scoring/finalize.py `
        --runs-dir $RunsDir `
        --blind-maps-dir $BlindMapsDir `
        --review-log $ReviewLog `
        --leaderboard-path $ScoresMd `
        --verdicts-dir $VerdictsDir `
        --runs-log $RunsLog
    if ($LASTEXITCODE -ne 0) { throw "finalize.py 全量出榜失败" }

    Write-Host "== [6/6] 严格断言三轮在线迁移、双指纹客观缓存与盲评重评实时生效 ==" -ForegroundColor Cyan
    python tests/assert_smoke.py $TmpDir
    if ($LASTEXITCODE -ne 0) { throw "双基线首次定稿断言失败" }

    # 验证开启 --allow-overwrite 但缺少 --reason 必须被拒绝
    $ErrorActionPreference = "Continue"
    python src/scoring/judge_submit.py `
        --pack-dir $stubPackDir --case-id case-01 `
        --judge-id judge-alpha --judge-model claude-opus `
        --D1 0.5 --D2 0.0 --D3 1.5 `
        --evidence "[重评复核 DECISIONS.md 与 code/app.py] 缺原因应被拒绝" `
        --note "验证缺原因拦截" `
        --review-log $ReviewLog `
        --allow-overwrite > $null 2>&1
    $noReasonExit = $LASTEXITCODE
    $ErrorActionPreference = "Stop"
    if ($noReasonExit -eq 0) { throw "开启 --allow-overwrite 但未提供 --reason 时不应放行" }

    # 模拟维护侧人工纠错（显式 --allow-overwrite + 非空 --reason）修改 EmptyStub 的 D3（1.0 -> 1.5），验证 finalize.py 秒级复用客观分缓存并实时刷新榜单
    python src/scoring/judge_submit.py `
        --pack-dir $stubPackDir --case-id case-01 `
        --judge-id judge-alpha --judge-model claude-opus `
        --D1 0.5 --D2 0.0 --D3 1.5 `
        --evidence "[重评复核 DECISIONS.md 与 code/app.py] 空壳模板按红线微调 D3" `
        --note "空壳模板未编写任何业务逻辑，人工纠错验证实时刷新" `
        --review-log $ReviewLog `
        --allow-overwrite --reason "冒烟测试验证人工纠错通道与客观缓存复用"
    if ($LASTEXITCODE -ne 0) { throw "EmptyStub 人工纠错覆盖提交失败" }

    python src/scoring/finalize.py `
        --runs-dir $RunsDir `
        --blind-maps-dir $BlindMapsDir `
        --review-log $ReviewLog `
        --leaderboard-path $ScoresMd `
        --verdicts-dir $VerdictsDir `
        --runs-log $RunsLog
    if ($LASTEXITCODE -ne 0) { throw "重评后二次 finalize.py 缓存复用汇总失败" }

    python tests/assert_smoke.py $TmpDir --after-rejudge
    if ($LASTEXITCODE -ne 0) { throw "重评后客观分缓存命中与榜单实时更新断言失败" }

    # 压测后再次复核隔离与各轮快照哈希、客观分防篡改摘要未受污染
    python tools/isolation_audit.py --runs-dir $RunsDir --blind-dir $BlindDir --blind-maps-dir $BlindMapsDir --draft-dir $DraftDir --objective-cache-dir "$TmpDir/objective-cache" --strict
    if ($LASTEXITCODE -ne 0) { throw "压测后 isolation_audit 复核未通过" }

    Remove-Item -Recurse -Force $TmpDir
    Write-Host "`nALL XIAONUO-V2.0 3-ROUND SMOKE & DUAL-BASELINE TESTS PASSED!" -ForegroundColor Green
}
catch {
    Write-Host "`n[SMOKE FAILED] $_" -ForegroundColor Red
    Write-Host "现场临时目录已保留以便排查：$TmpDir" -ForegroundColor Yellow
    exit 1
}
