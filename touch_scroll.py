"""全局触摸滚动支持。

Qt 自带的 QScroller 可以给任意 QAbstractScrollArea 添加惯性滚动。应用里的大多数
列表、日志、设置等滚动区域没有统一启用，导致触摸屏上只能拖动滚动条。这里通过
应用级事件过滤器，在控件显示时自动为所有可滚动控件安装触摸/鼠标拖拽滚动。
"""

from PyQt5 import QtCore, QtWidgets


_ENABLED_PROPERTY = "qsaaTouchScrollEnabled"
_FILTER_ATTR = "_qsaa_touch_scroll_filter"


def _scroll_target(widget):
    if isinstance(widget, QtWidgets.QAbstractScrollArea):
        viewport = widget.viewport()
        if viewport is not None:
            return viewport
    return None


def enable_touch_scroll(widget):
    """为单个可滚动控件启用触摸滚动（重复调用安全）。返回是否新启用。"""
    target = _scroll_target(widget)
    if target is None:
        return False
    try:
        if target.property(_ENABLED_PROPERTY):
            return False
    except Exception:
        pass

    try:
        target.setAttribute(QtCore.Qt.WA_AcceptTouchEvents, True)
    except Exception:
        pass

    grabbed = False
    # TouchGesture 处理真实触摸事件；LeftMouseButtonGesture 兼容把触摸模拟成
    # 鼠标事件的设备，也允许鼠标拖拽滚动。
    for gesture in (QtWidgets.QScroller.TouchGesture,
                    QtWidgets.QScroller.LeftMouseButtonGesture):
        try:
            QtWidgets.QScroller.grabGesture(target, gesture)
            grabbed = True
        except Exception:
            continue

    if not grabbed:
        return False

    try:
        target.setProperty(_ENABLED_PROPERTY, True)
    except Exception:
        pass

    # 轻微调整惯性参数，让触屏拖动更顺滑；失败时保持 QScroller 默认值。
    try:
        scroller = QtWidgets.QScroller.scroller(target)
        props = scroller.scrollerProperties()
        props.setScrollMetric(
            QtWidgets.QScrollerProperties.DragVelocitySmoothingFactor, 0.6
        )
        props.setScrollMetric(
            QtWidgets.QScrollerProperties.DecelerationFactor, 0.125
        )
        scroller.setScrollerProperties(props)
    except Exception:
        pass

    return True


def enable_touch_scrolling_for_tree(root):
    """为控件树中所有 QAbstractScrollArea 启用触摸滚动。"""
    if root is None:
        return 0

    count = 0
    if enable_touch_scroll(root):
        count += 1

    try:
        scroll_areas = root.findChildren(QtWidgets.QAbstractScrollArea)
    except Exception:
        scroll_areas = []

    for widget in scroll_areas:
        if enable_touch_scroll(widget):
            count += 1
    return count


class _TouchScrollEventFilter(QtCore.QObject):
    """控件显示时自动启用触摸滚动，覆盖运行时创建的弹窗和页面。"""

    def eventFilter(self, obj, event):
        if event.type() == QtCore.QEvent.Show:
            try:
                if isinstance(obj, QtWidgets.QAbstractScrollArea):
                    enable_touch_scroll(obj)
            except Exception:
                pass
        return False


def install_application_touch_scrolling(app=None):
    """安装全局事件过滤器；重复调用返回同一个过滤器。"""
    if app is None:
        app = QtWidgets.QApplication.instance()
    if app is None:
        return None

    existing = getattr(app, _FILTER_ATTR, None)
    if existing is not None:
        return existing

    event_filter = _TouchScrollEventFilter(app)
    app.installEventFilter(event_filter)
    setattr(app, _FILTER_ATTR, event_filter)

    # 对过滤器安装前已经创建的滚动控件立即启用
    try:
        for widget in app.allWidgets():
            if isinstance(widget, QtWidgets.QAbstractScrollArea):
                enable_touch_scroll(widget)
    except Exception:
        pass

    return event_filter
