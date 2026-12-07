# -*- mode: python ; coding: utf-8 -*-

from PyInstaller.utils.hooks import collect_submodules

a = Analysis(
    ['run.py'],
    pathex=[],
    binaries=[],
    datas=[('mwbpy/assets', 'mwbpy/assets')],
    # clip / hotkey 里有函数内的延迟导入，显式列上，避免单文件 exe 里
    # 出现 "No module named mwbpy.clip"（热键点了没反应、图片发不出去）。
    # pystray 的托盘后端走 pystray._win32，但它用动态导入，PyInstaller 静态扫描
    # 抓不到，运行时就 import 失败 → 托盘被禁用 → 点窗口✕直接退出（用户以为
    # “程序自己退了”）。这里把 pystray 全部子模块都收集进来。
    hiddenimports=(['mwbpy.backup', 'mwbpy.share', 'mwbpy.clip', 'mwbpy.hotkey',
                   'mwbpy.snap', 'mwbpy.snap_gui',
                   'pystray', 'PIL', 'PIL.IcoImagePlugin', 'PIL.ImageChops'] + collect_submodules('pystray')),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # 瘦身：numpy 被 PIL 的 hook 误收进包，但 mwbpy 从不调用 numpy（PIL 内仅 docstring /
    # TYPE_CHECKING / 函数内可选 import，已验证 import PIL.Image 不会加载 numpy），可安全剔除；
    # 其余为用不到的标准库与冷门 PIL 解码器（mwbpy 只用 Image/ImageDraw/ImageGrab/Png/Bmp/Jpeg）。
    excludes=[
        'numpy',
        'idlelib', 'turtledemo', 'lib2to3', 'ensurepip', 'distutils',
        'pydoc_data', 'test', 'tkinter.tix', 'turtle', 'antigravity',
        # 严禁排除任何 PIL.* 模块：PIL 内部存在硬依赖链——
        # ImagePalette 顶层 `from . import GimpGradientFile, GimpPaletteFile`，
        # 而 Image 模块加载即引入 ImagePalette；IcoImagePlugin 经 Image 间接依赖它们。
        # 一旦在冻结包里排除其中任一（PyInstaller 会把它变成 import 即报错的桩），
        # import PIL.IcoImagePlugin 整条链就会 ImportError（且常被 try/except 吞掉），
        # 导致托盘线程 KeyError:'ICO'、托盘静默消失、程序像崩溃。故保留全部 PIL 插件。
        # 瘦身只靠排除 numpy（PIL 不依赖 numpy，已验证安全）+ 上方标准库来实现。
    ],
    noarchive=False,
    optimize=1,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='mwbpy',
    icon='mwbpy/assets/mwbpy.ico',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
