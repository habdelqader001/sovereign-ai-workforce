"""The part of document reading that touches the bytes of a file.

Everything in this folder runs inside the parser sandbox: a throwaway container with no network,
a read-only file system and nothing of this machine mounted except its installed programs (/usr),
the job's documents (read-only) and one output folder. It therefore uses the standard library only
and imports nothing else from this project. The API process never parses an uploaded file itself;
it reads what this code wrote, as data.
"""
