import sys

def copy_chunked(src_path, dst_path, chunk_size=512):
    with open(src_path, "rb") as src, open(dst_path, "wb") as dst:
        total = 0
        while True:
            chunk = src.read(chunk_size)
            if not chunk:
                break
            dst.write(chunk)
            total += len(chunk)
    print("copied", src_path, "->", dst_path, "(", total, "bytes)")

for name in ["combined_relay.py", "arp_keepalive.py"]:
    copy_chunked("/remote/" + name, "/flash/" + name)
