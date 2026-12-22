"""Wrap a raw initramfs ("uInitrd") or a zImage ("uImage") in a legacy U-Boot image header.

The vendor U-Boot 2014.07 boots with `bootz <kernel> <initrd> <fdt>` and expects the
initrd in legacy image format (it loaded `uRamdisk` the same way under Android).
Format: 64-byte big-endian header, see U-Boot include/image.h (struct legacy_img_hdr).
"""
import struct
import sys
import time
import zlib

IH_MAGIC = 0x27051956
IH_OS_LINUX = 5
IH_ARCH_ARM = 2
IH_TYPE_KERNEL = 2
IH_TYPE_RAMDISK = 3
KERNEL_LOAD_ADDRESS = 0x80008000  # zImage is position independent and decompresses itself
IH_COMP_NONE = 0
NAME_LENGTH = 32


def legacy_header(payload: bytes, name: str, timestamp: int, image_type: int = IH_TYPE_RAMDISK) -> bytes:
    data_crc = zlib.crc32(payload) & 0xFFFFFFFF
    address = KERNEL_LOAD_ADDRESS if image_type == IH_TYPE_KERNEL else 0
    fields = dict(magic=IH_MAGIC, time=timestamp, size=len(payload), load=address, entry=address,
                  dcrc=data_crc, os=IH_OS_LINUX, arch=IH_ARCH_ARM, type=image_type,
                  comp=IH_COMP_NONE, name=name.encode()[:NAME_LENGTH - 1].ljust(NAME_LENGTH, b'\0'))
    pack = lambda header_crc: struct.pack(
        '>IIIIIIIBBBB32s', fields['magic'], header_crc, fields['time'], fields['size'],
        fields['load'], fields['entry'], fields['dcrc'], fields['os'], fields['arch'],
        fields['type'], fields['comp'], fields['name'])
    header_crc = zlib.crc32(pack(0)) & 0xFFFFFFFF
    return pack(header_crc)


def self_check() -> None:
    header = legacy_header(b'abc', 'test', 0)
    assert len(header) == 64
    magic, header_crc = struct.unpack('>II', header[:8])
    assert magic == IH_MAGIC
    assert zlib.crc32(header[:4] + b'\0\0\0\0' + header[8:]) & 0xFFFFFFFF == header_crc
    assert struct.unpack('>I', header[24:28])[0] == zlib.crc32(b'abc') & 0xFFFFFFFF
    kernel = legacy_header(b'abc', 'k', 0, IH_TYPE_KERNEL)
    assert struct.unpack('>II', kernel[16:24]) == (KERNEL_LOAD_ADDRESS, KERNEL_LOAD_ADDRESS) and kernel[30] == IH_TYPE_KERNEL


if __name__ == '__main__':
    self_check()
    source, target = sys.argv[1], sys.argv[2]
    image_type = IH_TYPE_KERNEL if len(sys.argv) > 3 and sys.argv[3] == 'kernel' else IH_TYPE_RAMDISK
    with open(source, 'rb') as initrd:
        payload = initrd.read()
    with open(target, 'wb') as wrapped:
        wrapped.write(legacy_header(payload, 'Debian ' + ('kernel' if image_type == IH_TYPE_KERNEL else 'initramfs'), int(time.time()), image_type) + payload)
    print(f'{target}: {len(payload)} B payload')
