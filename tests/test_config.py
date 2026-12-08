"""config.py 新增可配项(2026-08-15 批次):保存开关、归档、通知、追更间隔。

注意:不能用 importlib.reload 隔离配置文件路径——reload 会重新执行模块
顶层代码,把补丁过的 CONFIG_FILE 又指回真实路径,导致测试写坏真实配置
(踩过一次)。这里改为:导入后直接替换 CONFIG_FILE 属性(不发 reload),
默认值通过常量断言,持久化通过读取写出的文件断言。
"""
import json

import pytest


def test_ensure_data_dir_creates_private_dir(tmp_path, monkeypatch):
    """data 目录新创建时 0700:凭据(cookies/任务史/UP 清单)都在里面。

    回归(2026-11-23 审查,遗留项 23):data/ 曾以默认 umask(0755)落地,
    同机其他用户可读。只约束「新建」:已存在目录不追溯,不改变用户现有
    权限(exist_ok 不会改 mode)。
    """
    import os as _os
    import stat as _stat
    import runtime_paths
    if _os.name != "posix":
        pytest.skip("权限收紧仅 POSIX")
    target = tmp_path / "nested" / "data"
    monkeypatch.setenv("BD_DATA_DIR", str(target))
    assert runtime_paths.ensure_data_dir() == target
    assert target.is_dir()
    assert _stat.S_IMODE(target.stat().st_mode) == 0o700


@pytest.fixture()
def fresh_config(tmp_path, monkeypatch):
    import config as config_module
    monkeypatch.setattr(config_module, "CONFIG_FILE", tmp_path / "config.json")
    yield config_module


def test_defaults_match_documented_values(fresh_config):
    c = fresh_config
    assert c._DEFAULT_SAVE_DANMAKU is False
    assert c._DEFAULT_SAVE_SUBTITLE is False
    assert c._DEFAULT_SAVE_COVER is False
    assert c._DEFAULT_SORT_BY_UP is False
    assert c._DEFAULT_NOTIFY is True
    assert c._DEFAULT_AUTO_REFRESH_MINUTES == 30
    assert c.AUTO_REFRESH_MIN >= 10, "追更间隔下限不得低于 10 分钟(防风控)"


def test_set_and_persist(fresh_config):
    r = fresh_config.set_config({
        "save_danmaku": True, "save_subtitle": True, "save_cover": True,
        "sort_by_up": True, "notify": False, "auto_refresh_minutes": 60,
    })
    assert r["ok"]
    c = fresh_config.get_config()
    assert c["save_danmaku"] is True and c["save_subtitle"] is True
    assert c["save_cover"] is True and c["sort_by_up"] is True
    assert c["notify"] is False and c["auto_refresh_minutes"] == 60
    # 持久化:直接看写出的文件
    on_disk = json.loads(fresh_config.CONFIG_FILE.read_text(encoding="utf-8"))
    assert on_disk["auto_refresh_minutes"] == 60
    assert on_disk["save_danmaku"] is True


def test_auto_refresh_minutes_clamped(fresh_config):
    """追更间隔有下限(防风控),过小/过大都会被截到边界。"""
    fresh_config.set_config({"auto_refresh_minutes": 1})
    assert fresh_config.get_config()["auto_refresh_minutes"] == fresh_config.AUTO_REFRESH_MIN
    fresh_config.set_config({"auto_refresh_minutes": 99999})
    assert fresh_config.get_config()["auto_refresh_minutes"] == fresh_config.AUTO_REFRESH_MAX


def test_invalid_values_rejected_without_side_effect(fresh_config):
    before = fresh_config.get_config()
    r = fresh_config.set_config({"auto_refresh_minutes": "abc"})
    assert not r["ok"]
    assert fresh_config.get_config() == before
    assert not fresh_config.CONFIG_FILE.exists(), "失败不得写盘"


def test_bool_coercion(fresh_config):
    """前端可能送 true/false 之外的值(勾选框),一律按真假规整。"""
    r = fresh_config.set_config({"save_danmaku": "yes"})
    assert r["ok"]
    assert fresh_config.get_config()["save_danmaku"] is True
    r = fresh_config.set_config({"save_danmaku": 0})
    assert r["ok"]
    assert fresh_config.get_config()["save_danmaku"] is False


def test_empty_dir_rejected(fresh_config):
    """空串目录会静默解析成当前目录(Path(""))，下载会全部落进应用源码树。"""
    r = fresh_config.set_config({"download_dir": "   "})
    assert not r["ok"]


def test_unusable_download_dir_falls_back_with_startup_notice(tmp_path,
                                                               caplog):
    """配置里的下载目录建不出来(外接盘没挂上/无权限):回退默认目录必须留痕。

    此前启动加载 _clamp_value 吞掉异常、零日志地回退——新下载悄悄落进
    默认目录,用户以为「下到 NAS 上了」(2026-12-07 审查)。
    """
    import logging
    from pathlib import Path

    import storage
    import config as config_module

    blocker = tmp_path / "blocker"
    blocker.write_text("not a dir", encoding="utf-8")
    unusable = str(blocker / "downloads")  # 父路径是文件,mkdir 必失败
    spec = config_module._FIELDS["download_dir"]
    storage.clear_startup_notices()
    try:
        with caplog.at_level(logging.WARNING, logger="bd.config"):
            value = config_module._clamp_value(spec, unusable)
        assert value == config_module._DEFAULT_DOWNLOAD_DIR
        notices = [n for n in storage.get_startup_notices()
                   if n["kind"] == "download_dir_fallback"]
        assert len(notices) == 1, "目录回退必须留下可展示的自检条目"
        detail = notices[0]["detail"]
        assert "不可用" in detail and "默认目录" in detail
        assert str(Path.home()) not in detail, \
            "自检文案会进诊断导出,不得带家目录"
        assert notices[0]["configured"] == unusable
        assert any("已回退默认目录" in rec.getMessage()
                   for rec in caplog.records), "必须写 warning 日志"
    finally:
        storage.clear_startup_notices()


def test_usable_download_dir_records_nothing(tmp_path):
    import storage
    import config as config_module

    storage.clear_startup_notices()
    try:
        target = tmp_path / "ok-downloads"
        value = config_module._clamp_value(
            config_module._FIELDS["download_dir"], str(target))
        assert value == target and target.is_dir()
        assert storage.get_startup_notices() == [], \
            "目录可用时不要制造噪音"
    finally:
        storage.clear_startup_notices()


def test_display_without_home_folds_home_directory():
    from pathlib import Path

    import config as config_module

    home = str(Path.home())
    assert config_module._display_without_home(home + "/x") == "~/x"
    assert config_module._display_without_home("/Volumes/NAS/bili") == \
        "/Volumes/NAS/bili"


def test_set_config_auto_refresh_minutes_wakes_scheduler(fresh_config, monkeypatch):
    """改追更间隔立即唤醒调度线程(TECH-05):否则最长要等满旧周期才生效。"""
    import auto_refresh

    monkeypatch.setattr(fresh_config, "AUTO_REFRESH_MINUTES", 30)
    calls = []
    monkeypatch.setattr(auto_refresh, "notify_config_changed",
                        lambda: calls.append(1))

    assert fresh_config.set_config({"theme": "dark"})["ok"]
    assert calls == [], "其它配置变更不打扰调度线程"

    assert fresh_config.set_config({"auto_refresh_minutes": 45})["ok"]
    assert calls == [1], "间隔变更必须唤醒调度线程"


def test_set_config_persists_only_patched_fields_after_startup_fallback(
        tmp_path, monkeypatch):
    """启动回退后改任意设置,不得把回退路径永久写进配置文件(2026-12-08 复盘 F1)。

    启动时下载目录建不出来(外接盘没挂上) → 运行时值被钳制成默认目录,磁盘里
    仍是用户配的原值。此前 set_config 把**全部**运行时值序列化写盘,改一个
    主题就把回退目录漂成永久配置——自检文案写着「本次已回退」,实际成了
    永久改写(用户原配置丢失)。磁盘文件是用户设置的真相。
    """
    import json

    import config as config_module
    import storage

    blocker = tmp_path / "blocker"
    blocker.write_text("not a dir", encoding="utf-8")
    configured = str(blocker / "downloads")   # 用户配置的原值(建不出来)
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({"download_dir": configured}),
                        encoding="utf-8")
    monkeypatch.setattr(config_module, "CONFIG_FILE", cfg_file)

    storage.clear_startup_notices()
    try:
        # 模拟启动钳制:运行时值变成默认目录,磁盘文件不动。
        fallback = config_module._clamp_value(
            config_module._FIELDS["download_dir"], configured)
        assert fallback != configured
        monkeypatch.setattr(config_module, "DOWNLOAD_DIR", fallback)
        notices = [n for n in storage.get_startup_notices()
                   if n["kind"] == "download_dir_fallback"]
        assert len(notices) == 1, "回退必须留自检条目"
        assert "本次已回退" in notices[0]["detail"]

        assert config_module.set_config({"theme": "dark"})["ok"]
        on_disk = json.loads(cfg_file.read_text(encoding="utf-8"))
        assert on_disk["theme"] == "dark"
        assert on_disk["download_dir"] == configured, \
            "改主题不得把回退路径写进配置:磁盘是用户设置的真相"

        # patch 里的字段本身当然要落盘。
        target = str(tmp_path / "real-downloads")
        assert config_module.set_config({"download_dir": target})["ok"]
        on_disk = json.loads(cfg_file.read_text(encoding="utf-8"))
        assert on_disk["download_dir"] == target
    finally:
        storage.clear_startup_notices()
