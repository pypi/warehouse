# Archive Formats

Wheels and source distributions use the ZIP and tar format to distribute
multiple files within a single artifact. To avoid archive differential / confusion
attacks due to complexities of archive formats, PyPI rejects archives which
use unnecessary and uncommon features of archives, such as archives that are
designated for multiple disks or archives that are constructed to intentionally
confuse archive implementations.

This page details some of the the archive format features that PyPI rejects so if you
encounter an error you can debug the issue and upload the fixed archive to PyPI.

## Wheels

Wheels (also known as "built distributions") use the ZIP format, and are subject to the following restrictions.

### Multiple or malformed central directory

Archives often support having multiple central directories
or indexes to allow for "append-only" updates. This is not allowed in archives
on PyPI to avoid confusion while handling multiple central directories.
Additionally, central directories must be specified correctly such that
none of the central directory can be missed or misinterpreted
(such as the offset within the archive, size, etc).

### Missing file in central directory

This error occurs when a file is within the archive but the
file is not recorded in the central directory. This may occur when
a file is "deleted" by removal from the central directory but its
contents are not removed from the archive file itself. This can also
occur if the central directory references a file whose data is not
within the archive.

### Mismatched compression method

Each file's local header and central directory entry must specify the same
compression method. Otherwise, ZIP readers can interpret the same file data
differently depending on which header they use.

### Duplicate file entries

There is more than one entry that shares the same name as another entry
within the archive, either within the "central directory" of file entries
or multiple entries. This is disallowed as some implementations process
duplicates differently.

### Filename is not valid

The names of files within the archive must all be UTF-8 encoded bytes
without unprintable characters.
Unprintable characters as the Unicode codepoints `0x00-0x20` and `0x7F`.

### Negative offset

One of the relative offsets specified within the archive
is negative instead of positive.

### Duplicate extra metadata

There is two or more ZIP extra metadata field
with the same ID that have security relevance, such
as marking a ZIP as ZIP64 or defining the Unicode filename.

### Trailing data or comments

PyPI currently rejects the following:

- Appended or prepended data on a ZIP
- Comments on a ZIP's members
- Trailing (archive-level) comments on a ZIP, _if_ those comments are
  confusable with ZIP control structures

!!! info

    In the future, PyPI will reject all ZIP comments,
    regardless of their contents.

## Source distributions

Source distributions use the "tarball" (gzipped tar archive)
format, and are subject to the following restrictions.

### Source distributions must be in pax format

The [source distribution specification](https://packaging.python.org/en/latest/specifications/source-distribution-format/)
says that source distributions must be in pax format. That means that V7 and GNU tarballs
are **not** valid source distributions.

!!! info

    PyPI currently allows GNU-style tarballs for compatibility reasons.
    In the future, PyPI will warn users when uploading GNU-style tarballs,
    and shortly thereafter will begin to reject them.

### Sparse members are not allowed

Source distributions may not contain GNU or pax-style sparse
members. These are not allowed in archives on PyPI because
they're not (directly) part of the pax standard,
and are handled in various inconsistent ways by different
tar parsers.

### Contiguous members are not allowed

Source distributions may not contain members that are marked
as "contiguous" rather than as a normal regular file.

These are not allowed in archives on PyPI because they're
underspecified by the pax standard and are handled
in various inconsistent ways by different tar parsers.

## Further reading

This [white paper](https://www.usenix.org/system/files/usenixsecurity25-you.pdf) details many aspects of ZIPs, differentials, and exploitable archive features.
