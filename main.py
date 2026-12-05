"""UIBE 成长惠园自动报名入口（零第三方依赖版）。

用法：
  python main.py --mock                       用假数据测试策略
  python main.py --list                       列出报名中/未开始的课程及处理方式（直接报名/需审批/排除原因）
  python main.py                              登录后单次运行（默认 dry-run，只打印不报名）
  python main.py --loop --live                循环轮询并真实报名
  python main.py --review                     逐门审批（y 同意 / n 拒绝 / 回车跳过）
  python main.py --check-network              诊断系统代理 / TUN / 直连下能否访问学校网站
  python main.py --pending                    查看待审批课程（不需要登录）
  python main.py --approve ID [ID ...]        同意报名
  python main.py --reject ID [ID ...]         拒绝
  python main.py --import-timetable 课表.docx  从教务系统导出的 Word 课表生成 timetable.yaml
  python main.py --probe                      采集报名对话框（只打开不提交）

后台运行 / 开机自启：
  python main.py --save-secret uibe_password  把密码存进 Windows 凭据管理器（后台登录用）
  python main.py --test-notify                测试手机通知
  python main.py --install-autostart          登录 Windows 时自动在后台运行（任务计划程序）
  python main.py --uninstall-autostart        取消自启
  python main.py --daemon --live              手动以后台模式运行（日志写入 logs/enroll.log）
"""
from __future__ import annotations

import argparse
from datetime import datetime
import getpass
import logging
import logging.handlers
import msvcrt
from pathlib import Path
import subprocess
import sys

from enroll import clock
from enroll.approvals import APPROVED, REJECTED, ApprovalStore
from enroll.auth import LoginError
from enroll.client import MockClient, UibeClient
from enroll.config import load_config
from enroll.jsonfile import load_json
from enroll.keystore import NAMES, set_secret
from enroll.notify import Notifier
from enroll.runner import Runner
from enroll.timetable import import_docx, save_timetable

TASK_NAME = "UIBE成长惠园自动报名"
HERE = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent


def setup_logging(log_file: Path | None):
    handlers = []
    if sys.stdout is not None:  # pythonw / 无窗口模式下没有控制台
        handlers.append(logging.StreamHandler(sys.stdout))
    if log_file:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.handlers.RotatingFileHandler(
            log_file, maxBytes=2_000_000, backupCount=5, encoding="utf-8"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%m-%d %H:%M:%S", handlers=handlers, force=True)


def single_instance(lock_path: Path):
    """防止开机自启和手动运行同时跑两份。返回的文件对象需保持打开。"""
    f = open(lock_path, "a+", encoding="utf-8")
    try:
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        logging.error("已有一个后台实例在运行（%s 被占用），本次退出", lock_path)
        sys.exit(0)
    return f


def install_autostart(config: str):
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable).resolve()
        bg_exe = exe.with_name(exe.stem + "_w.exe")
        target_exe = bg_exe if bg_exe.exists() else exe
        args = f'-c "{Path(config).resolve()}" --daemon --live'
    else:
        target_exe = Path(sys.executable).with_name("pythonw.exe")
        args = f'"{HERE / "main.py"}" -c "{Path(config).resolve()}" --daemon --live'
    ps = f"""
$a = New-ScheduledTaskAction -Execute '{target_exe}' -Argument '{args.replace("'", "''")}' -WorkingDirectory '{HERE}'
$t = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\\$env:USERNAME"
$t.Delay = 'PT1M'
$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
     -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 5) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName '{TASK_NAME}' -Action $a -Trigger $t -Settings $s -Force `
     -Description '定时检查成长惠园课程，按规则自动报名并推送通知' | Out-Null
Start-ScheduledTask -TaskName '{TASK_NAME}'
"""
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=True)
    logging.info("已创建任务计划“%s”：登录 Windows 1 分钟后在后台启动，并已立即启动一次。日志：%s",
                 TASK_NAME, HERE / "logs" / "enroll.log")


def uninstall_autostart():
    subprocess.run(["powershell", "-NoProfile", "-Command",
                    f"Stop-ScheduledTask -TaskName '{TASK_NAME}' -ErrorAction SilentlyContinue; "
                    f"Unregister-ScheduledTask -TaskName '{TASK_NAME}' -Confirm:$false"], check=True)
    logging.info("已删除任务计划“%s”", TASK_NAME)


def manage_approvals(cfg, args) -> None:
    store = ApprovalStore(cfg.approvals_file)
    if args.approve:
        logging.info("已同意：%s", " ".join(store.decide(args.approve, APPROVED)) or "无")
    if args.reject:
        logging.info("已拒绝：%s", " ".join(store.decide(args.reject, REJECTED)) or "无")
    done = {r["id"] for r in load_json(cfg.state_file, []) if r.get("success")}
    now = clock.now().isoformat()
    approved = sorted(((k, v) for k, v in store.data.items()
                       if v["status"] == APPROVED and v["end"] > now and k not in done),
                      key=lambda kv: kv[1]["start"])
    for aid, e in approved:
        st = datetime.fromisoformat(e["start"])
        logging.info("[已同意·未报名] ID=%s  %s  %s  %s分  [%s]  取消：--reject %s",
                     aid, e["title"], f"{st:%m-%d(%a) %H:%M}", e["credits"], e["platform"], aid)
    items = store.pending()
    if not items:
        logging.info("没有待审批的课程")
    for aid, e in items:
        st = datetime.fromisoformat(e["start"])
        en = datetime.fromisoformat(e["end"])
        deadline = f" 报名截止{datetime.fromisoformat(e['signup_end']):%m-%d %H:%M}" if e.get("signup_end") else ""
        logging.info("ID=%s  %s  %s %s-%s  %s分  [%s]%s",
                     aid, e["title"], f"{st:%m-%d(%a)}", f"{st:%H:%M}", f"{en:%H:%M}",
                     e["credits"], e["platform"], deadline)


def review_approvals(cfg) -> None:
    """逐门询问：y 同意 / n 拒绝 / 回车跳过。"""
    store = ApprovalStore(cfg.approvals_file)
    items = store.pending()
    if not items:
        print("没有待审批的课程")
        return
    for aid, e in items:
        st, en = datetime.fromisoformat(e["start"]), datetime.fromisoformat(e["end"])
        su = f"{datetime.fromisoformat(e['signup_start']):%m-%d %H:%M}" if e.get("signup_start") else "?"
        print(f"\n{e['title']}\n  {st:%m-%d(%a) %H:%M}-{en:%H:%M}  {e['credits']}分  [{e['platform']}]"
              f"\n  报名开始 {su}  原因：{e.get('reason', '')}")
        ans = input("  同意报名？[y]同意 / [n]拒绝 / 回车跳过：").strip().lower()
        if ans in ("y", "yes", "是", "同意"):
            store.decide([aid], APPROVED); print("  → 已同意")
        elif ans in ("n", "no", "否", "拒绝"):
            store.decide([aid], REJECTED); print("  → 已拒绝")
    print("\n后台程序会在 30 秒内读取审批结果，已开放的课程立即报名。")


def write_timetable(cfg, docx: str) -> None:
    try:
        data = import_docx(docx)
    except ValueError as e:
        sys.exit(f"课表导入失败：{e}")
    save_timetable(cfg.timetable_file, data["periods"], data["classes"])
    logging.info("已导入 %d 节课到 %s（含周末课；不需要拦截的课可在网页配置台删掉）",
                 len(data["classes"]), cfg.timetable_file)
    for c in data["classes"]:
        logging.info("  周%s 第%s节 %s（%s周）", "一二三四五六日"[c["weekday"] - 1],
                     ",".join(map(str, c["periods"])), c["name"], c["weeks"])
    for w in data["warnings"]:
        logging.warning("  %s", w)


def apply_cli(cfg, args):
    """命令行参数对配置的覆盖；后台热加载 config.yaml 后也走这里，保证 --live/--mock 等不被冲掉。"""
    if args.live:
        cfg.dry_run = False
    if args.login:
        cfg.login_method = args.login
    if args.daemon:
        cfg.interactive = False
    if args.mock:
        cfg.notify.channels = []
        cfg.notify.reply_approval = False
        cfg.mail_listener_enabled = False
        cfg.approvals_file = cfg.probe_dir / "mock_approvals.json"
        cfg.state_file = cfg.probe_dir / "mock_state.json"
        cfg.enrolled_file = cfg.probe_dir / "mock_enrolled.json"
        cfg.probe_dir.mkdir(exist_ok=True)
    return cfg


def main():
    p = argparse.ArgumentParser(description="UIBE 成长惠园自动报名")
    p.add_argument("-c", "--config", default=str(HERE / "config.yaml") if getattr(sys, "frozen", False) else "config.yaml")
    p.add_argument("--mock", action="store_true", help="使用假数据")
    p.add_argument("--list", action="store_true", help="列出课程和处理方式")
    p.add_argument("--probe", action="store_true", help="登录并采集页面")
    p.add_argument("--loop", action="store_true", help="循环轮询")
    p.add_argument("--live", action="store_true", help="真实报名（覆盖配置中的 dry_run）")
    p.add_argument("--login", choices=["auto", "cookie", "password", "cas"], help="覆盖配置中的登录方式")
    p.add_argument("--pending", action="store_true", help="查看待审批课程")
    p.add_argument("--approve", nargs="+", metavar="ID", help="同意报名")
    p.add_argument("--reject", nargs="+", metavar="ID", help="拒绝报名")
    p.add_argument("--import-timetable", metavar="DOCX", help="导入 Word 课表")
    p.add_argument("--daemon", action="store_true", help="后台模式：循环运行、写日志文件、不等待键盘输入")
    p.add_argument("--save-secret", choices=NAMES, help="保存密码/密钥到 Windows 凭据管理器")
    p.add_argument("--test-notify", action="store_true", help="发送一条测试通知")
    p.add_argument("--install-autostart", action="store_true", help="设置登录 Windows 后自动后台运行")
    p.add_argument("--uninstall-autostart", action="store_true", help="取消自启")
    p.add_argument("--review", action="store_true", help="逐门审批待审批课程")
    p.add_argument("--check-network", action="store_true", help="诊断代理/TUN/直连下能否访问学校网站")
    args = p.parse_args()

    cfg_path = Path(args.config)
    if not cfg_path.exists():
        example = cfg_path.with_name("config.example.yaml")
        if args.mock and example.exists():
            cfg_path = example
        else:
            sys.exit(f"找不到配置文件：{cfg_path}（请先将 config.example.yaml 复制为 config.yaml 并修改配置）")

    cfg = load_config(cfg_path)
    setup_logging(cfg.log_file if args.daemon else None)

    if args.save_secret:
        v = getpass.getpass(f"请输入 {args.save_secret}（不回显）: ")
        if v:
            set_secret(args.save_secret, v)
            logging.info("已保存 %s 到 Windows 凭据管理器", args.save_secret)
        return
    if args.test_notify:
        if not cfg.notify.channels:
            logging.warning("config.yaml 的 notify.channels 为空，只会打印到终端")
        Notifier(cfg.notify).send("成长惠园自动报名：测试通知",
                                  f"{datetime.now():%m-%d %H:%M} 收到这条说明通知配置正确。\n"
                                  "审批时回复邮件第一行写\"同意 ID\"或\"拒绝 ID\"。")
        return
    if args.check_network:
        from enroll.network import diagnose
        print(diagnose())
        return
    if args.review:
        review_approvals(cfg)
        return
    if args.install_autostart:
        install_autostart(str(cfg_path))
        return
    if args.uninstall_autostart:
        uninstall_autostart()
        return
    if args.import_timetable:
        write_timetable(cfg, args.import_timetable)
        return
    if args.pending or args.approve or args.reject:
        manage_approvals(cfg, args)
        return
    apply_cli(cfg, args)
    client = MockClient(cfg) if args.mock else UibeClient(cfg)
    runner = Runner(cfg, client, reload=lambda: apply_cli(load_config(cfg_path), args))
    logging.info("课表：%d 节课，学期第 1 周周一：%s", len(cfg.timetable.slots),
                 cfg.timetable.semester_start or "未设置（所有课按每周都上处理）")

    if args.daemon:
        lock = single_instance(HERE / ".daemon.lock")  # noqa: F841 进程结束时自动释放
        try:
            runner.run_forever()
        except KeyboardInterrupt:
            logging.info("已退出")
        except Exception:
            logging.exception("后台进程异常退出")
            runner.notifier.send("⚠ 自动报名后台进程异常退出", "任务计划会在 5 分钟后自动重启，详见 logs/enroll.log")
            raise
        return

    try:
        client.login()
        if args.list:
            runner.explain()
            return
        if args.probe:
            d = client.probe()
            logging.info("页面已保存到 %s", d)
        elif args.loop:
            lock = single_instance(HERE / ".daemon.lock")  # noqa: F841
            runner.run_forever()
        else:
            runner.run_once()
    except LoginError as e:
        logging.error("登录失败：%s", e)
        sys.exit(1)
    except KeyboardInterrupt:
        logging.info("已退出")


if __name__ == "__main__":
    main()
