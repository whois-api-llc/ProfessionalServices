import ipaddress
import numpy as np
from geoip_fast import GeoDB

db = GeoDB("geoip.wxgeo")

# Starting from text
ips = ["8.8.8.8", "1.1.1.1"]
for ip, rec_id in zip(ips, db.find(ips)):
    print(ip, db.record(rec_id))

# Starting from integers
ints = np.array([134744072, 16843009], dtype=np.uint32)
for n, rec_id in zip(ints, db.find_v4_ints(ints)):
    print(ipaddress.IPv4Address(int(n)), db.record(rec_id))
