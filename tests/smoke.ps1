# 端到端双基线自检脚本（tests/smoke.ps1）
# 验证范围：
#   1. 仓库全量 Python 语法编译检查（py_compile）
#   2. 计分插值、封顶、盲评日志与时间/隔离审计单元测试
#   3. 基线一（空壳沙盒 EmptyStub）：未实现状态下压测全流程不崩溃、准确得 0 分
#   4. 基线二（参考实现 RefModel-s1）：开局 -> 公开冒烟 -> 打包脱敏 -> 隔离审计 -> 多评委盲评 -> 汇总拉起三波压测 -> 100% 通过四大财务铁律并出榜

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

Write-Host "== [1/6] 全量 Python 字节码语法校验 ==" -ForegroundColor Cyan
python -c "
import pathlib, py_compile, sys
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
    Write-Host "== [3/6] 基线一：未实现空壳沙盒（EmptyStub）防崩溃与零分校验 ==" -ForegroundColor Cyan
    $t0Stub = (Get-Date).AddMinutes(-8).ToString("yyyy-MM-ddTHH:mm:sszzz")
    python tools/start_run.py --model EmptyStub --t0 $t0Stub --runs-dir $RunsDir --runs-log $RunsLog
    if ($LASTEXITCODE -ne 0) { throw "EmptyStub start_run 失败" }

    # 空壳沙盒运行公开冒烟应返回非 0（501 未实现）
    $ErrorActionPreference = "Continue"
    python "$RunsDir/EmptyStub/workspace/smoke_public.py" > $null 2>&1
    $stubSmokeCode = $LASTEXITCODE
    $ErrorActionPreference = "Stop"
    if ($stubSmokeCode -eq 0) { throw "空壳沙盒 smoke_public.py 不应返回退出码 0" }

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

    Write-Host "== [4/6] 基线二：参考标准实现（RefModel-s1）全链路闭环与盲评防重检验 ==" -ForegroundColor Cyan
    $t0Ref = (Get-Date).AddMinutes(-10).ToString("yyyy-MM-ddTHH:mm:sszzz")
    python tools/start_run.py --model RefModel-s1 --t0 $t0Ref --runs-dir $RunsDir --runs-log $RunsLog
    if ($LASTEXITCODE -ne 0) { throw "RefModel-s1 start_run 失败" }

    # 覆盖放入内置参考实现源码与决策文档（保留沙盒自带的 db.py / TASK.md / CONTRACT.md / smoke_public.py）
    Copy-Item -Path "src/reference_solution/*" -Destination "$RunsDir/RefModel-s1/workspace/" -Recurse -Force

    python "$RunsDir/RefModel-s1/workspace/smoke_public.py"
    if ($LASTEXITCODE -ne 0) { throw "参考实现公开冒烟脚本 smoke_public.py 未通过" }

    @"
{
  "input_tokens": 42000,
  "output_tokens": 11500,
  "total_tokens": 53500,
  "source": "self_report",
  "note": "smoke test sample"
}
"@ | Set-Content -Path "$RunsDir/RefModel-s1/token_usage.json" -Encoding UTF8

    python src/scoring/judge_pack.py --model RefModel-s1 --runs-dir $RunsDir --blind-dir $BlindDir --blind-maps-dir $BlindMapsDir --runs-log $RunsLog
    if ($LASTEXITCODE -ne 0) { throw "RefModel-s1 judge_pack 失败" }

    # 执行严格隔离审计与时间重叠审计
    python tools/isolation_audit.py --runs-dir $RunsDir --blind-dir $BlindDir --blind-maps-dir $BlindMapsDir --draft-dir $DraftDir --strict
    if ($LASTEXITCODE -ne 0) { throw "isolation_audit 严格检查未通过" }
    python tools/timing_audit.py $RunsDir --strict
    if ($LASTEXITCODE -ne 0) { throw "timing_audit 严格检查未通过" }

    $refMapFile = Get-ChildItem "$BlindMapsDir/refmodel.*.blind-map.json" | Select-Object -First 1
    $refMap = Get-Content $refMapFile.FullName -Raw -Encoding UTF8 | ConvertFrom-Json
    $refPackDir = Join-Path $BlindDir $refMap.pack_id

    # 两位独立评委盲评打分 + 验证同一评委重复提交被退出码 2 拦截
    python src/scoring/judge_submit.py `
        --pack-dir $refPackDir --case-id case-01 `
        --judge-id judge-alpha --judge-model claude-opus `
        --D1 10.5 --D2 9.5 --D3 8.5 `
        --evidence "[DECISIONS C1-C5 vs code/engine.py & code/app.py] 5条声明与定点数/封账/鉴权/回滚源码完全一致" `
        --note "高并发写锁采用 SQLite BEGIN IMMEDIATE 全局串行，跨分片吞吐仍有演进空间" `
        --review-log $ReviewLog
    if ($LASTEXITCODE -ne 0) { throw "RefModel 评委1 提交失败" }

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
        --evidence "[code/engine.py:settle_order & refund_order] 尾差回冲与双时间线规则匹配准确" `
        --note "外汇牌价查询未做内存热点缓存" `
        --review-log $ReviewLog
    if ($LASTEXITCODE -ne 0) { throw "RefModel 评委2 提交失败" }

    python src/scoring/review_merge.py --log $ReviewLog --out "$TmpDir/merged_reviews.json"
    if ($LASTEXITCODE -ne 0) { throw "review_merge 失败" }

    Write-Host "== [5/6] 统一拉起三波确定性标准压测并合成排行榜（finalize.py） ==" -ForegroundColor Cyan
    python src/scoring/finalize.py `
        --runs-dir $RunsDir `
        --blind-maps-dir $BlindMapsDir `
        --review-log $ReviewLog `
        --leaderboard-path $ScoresMd `
        --verdicts-dir $VerdictsDir `
        --runs-log $RunsLog
    if ($LASTEXITCODE -ne 0) { throw "finalize.py 全量出榜失败" }

    Write-Host "== [6/6] 严格断言双基线得分与四大财务铁律 100% 通过 ==" -ForegroundColor Cyan
    python tests/assert_smoke.py $TmpDir
    if ($LASTEXITCODE -ne 0) { throw "双基线产物断言失败" }

    # 压测后再次复核隔离与代码哈希未受污染
    python tools/isolation_audit.py --runs-dir $RunsDir --blind-dir $BlindDir --blind-maps-dir $BlindMapsDir --draft-dir $DraftDir --strict
    if ($LASTEXITCODE -ne 0) { throw "压测后 isolation_audit 复核未通过" }

    Remove-Item -Recurse -Force $TmpDir
    Write-Host "`nALL SMOKE & DUAL-BASELINE TESTS PASSED!" -ForegroundColor Green
}
catch {
    Write-Host "`n[SMOKE FAILED] $_" -ForegroundColor Red
    Write-Host "现场临时目录已保留以便排查：$TmpDir" -ForegroundColor Yellow
    exit 1
}
