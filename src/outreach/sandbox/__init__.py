"""Sandbox mode (env SANDBOX_EMAIL): test the full flow without emailing a real person.

Modules: policy (on/off, the single source of truth), mailer (recipient override), ledger
(every sandbox Store write), recording (the Store wrapper), cleanup (undo). No re-exports
here, so importing one module never pulls in the others.
"""
