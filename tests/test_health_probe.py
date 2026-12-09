"""P1 状态位脱钩守卫：Browser.up() 双条件 + health() 异常分支不谎报。

2026-12-09 嘉鹅案（dc_a8b9c6340509）：chromium 进程全灭后 /health 仍报
browser_up=True —— 旧 up() 只查 ctx 引用非 None（playwright 对象在进程
死后引用照样在），health() 的 except 分支还补一刀 return (True, False)。
修复口径（老大亲定）：进程存在性 + 通道 round-trip 双条件，任一不满足即 False。
"""
import buyin_worker as bw


class _DeadCtx:
    """模拟进程已灭的 playwright context：CDP 往返必抛。"""
    def cookies(self):
        raise RuntimeError('Target closed')


class _LiveCtx:
    def cookies(self):
        return []


def _mk_browser(ctx=None, profile_dir='/tmp/fake-profile'):
    b = bw.Browser.__new__(bw.Browser)
    b.ctx = ctx
    b.profile_dir = profile_dir
    b.label = '测试端'
    return b


def test_no_ctx_false():
    assert _mk_browser(ctx=None).up() is False


def test_proc_dead_false(monkeypatch):
    monkeypatch.setattr(bw, '_browser_proc_alive', lambda p: False)
    assert _mk_browser(ctx=_LiveCtx()).up() is False


def test_channel_dead_false(monkeypatch):
    monkeypatch.setattr(bw, '_browser_proc_alive', lambda p: True)
    assert _mk_browser(ctx=_DeadCtx()).up() is False


def test_both_alive_true(monkeypatch):
    monkeypatch.setattr(bw, '_browser_proc_alive', lambda p: True)
    assert _mk_browser(ctx=_LiveCtx()).up() is True


def test_health_exception_reports_down(monkeypatch):
    """旧病灶守卫：health() 内部抛错曾 return (True, False)（死浏览器报活）。"""
    monkeypatch.setattr(bw.Browser, 'up', lambda self: True)
    b = _mk_browser(ctx=_DeadCtx())
    b.page = None
    up, _logged = b.health()
    assert up is False
