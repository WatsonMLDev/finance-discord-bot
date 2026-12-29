---
id: monthly-cloud-storage
category: utilities/cloud-storage
merchant_display: Example Cloud Drive
priority: 20
status: active
match:
  merchant_name:
    regex: "^Example Cloud (Drive|Backup)$"
  payment_channel: online
  amount_min: 5.00
  amount_max: 20.00
---

Synthetic example Recognition Pattern for a recurring monthly cloud backup
subscription.
