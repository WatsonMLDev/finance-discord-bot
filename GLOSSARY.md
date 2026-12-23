# Personal Finance & Folder-Agent Assistant

Tracks personal financial activity across accounts for accurate long-term budgeting, using conversational clarification and folder-driven agent workflows.

## Language

### Financial Activity

**Linked Account**:
A personal bank, credit card, or financial account monitored for transaction and transfer activity.
_Avoid_: Connection, institution, wallet

**Pending Hold**:
A temporary pre-authorization on a Linked Account (such as at a gas pump or restaurant) whose amount or merchant text may change when it settles.
_Avoid_: Initial charge, temp charge, pre-charge

**Posted Transaction**:
A settled debit or credit permanently recorded on a Linked Account, optionally superseding an earlier Pending Hold.
_Avoid_: Final charge, swipe

**Internal Transfer**:
A movement of funds between two Linked Accounts owned by the user (such as a savings transfer or credit card payment), relocating money rather than representing external spending or income.
_Avoid_: Self-payment, account hop

**Annotation**:
The user's plain-language explanation of what a charge or Internal Transfer was actually for—capturing the real merchant, items bought, or purpose of moving money—recorded while memory is fresh.
_Avoid_: Note, comment, correction

**Inquiry**:
An assistant-initiated clarification prompt asking the user to explain an ambiguous charge, unrecognizable merchant, or unexplained Internal Transfer.
_Avoid_: Alert, notification, flag

**Flag**:
A user-confirmed marker placed on a transaction after conversation to designate follow-up action or special budget handling (such as disputing a charge, tracking reimbursement, canceling a subscription, or marking a one-off anomaly).
_Avoid_: Tag, star, alert

**Recognition Pattern**:
A durable classification rule learned from past user explanations so recurring transactions or Internal Transfers are organized automatically without asking again.
_Avoid_: Heuristic, filter, memory

### Assistant Context

**Method**:
The shared, read-only collection of playbooks, templates, and instructions that defines how the assistant organizes and evaluates financial activity.
_Avoid_: Harness, prompt library, runtime folder

**Vault**:
The user's private collection of personal financial rules—such as learned Recognition Patterns, budget definitions, and privacy exclusions—kept strictly separate from the shared Method.
_Avoid_: Instance, personal repo, data directory
