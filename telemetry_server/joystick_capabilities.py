"""Windows joystick capabilities used for wheel identification."""

import ctypes


class JoystickCapabilities(ctypes.Structure):
    """Match the JOYCAPSW structure used by the Windows joystick API."""

    _fields_ = [
        ("vendor_id", ctypes.c_uint16), ("product_id", ctypes.c_uint16),
        ("name", ctypes.c_wchar * 32), ("xyz_ranges", ctypes.c_uint32 * 6),
        ("button_count", ctypes.c_uint32), ("other_capabilities", ctypes.c_uint32 * 12),
        ("registry_key", ctypes.c_wchar * 32), ("driver", ctypes.c_wchar * 260),
    ]
