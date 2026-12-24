# ruff: noqa: E501  (prose and SQL read better on one line)
"""On-premise banks: their clients' data stays in the bank's own database (ADR 0010).

A bank with deployment_model 'on_prem' runs Ficium's connector (connector/) beside its database. This
package is Ficium's side of it. For every other bank it does nothing.

    refs      what stands in Ficium's database where a client's data would be
    keep      giving something to the bank to keep, and getting a reference for it
    filling   putting the bank's values where the references are, while an answer goes out
    files     documents: the same calls as core/storage.py, for paths that start with onprem/
    queue     the sealed messages between here and the connector
    wire      how they are sealed and signed (the same file as the connector's)

What is about a client goes to the bank; what is written to a client goes through Ficium, because that
is how it reaches them. Deal numbers, stages and dates stay here: the marketplace runs on them, and they
name nobody.
"""
