---
title: File Storage and Deletion
---

# File Storage and Deletion

PyPI stores information about projects separately from the distribution files
that users download. Understanding the difference can help you decide whether
to delete a project, release, or file.

## Where data is stored

- Warehouse, the software behind PyPI, stores project, release, and file
  metadata in its database. This information is used to present project pages
  and the [index APIs](https://docs.pypi.org/api/index-api/) used by installers.
- Distribution files, such as wheels and source distributions, are stored in
  object storage. Uploads go to archive storage and are copied asynchronously
  to storage used to serve downloads. See the [system architecture](architecture.md)
  for the production storage and CDN setup.
- PyPI also publishes [BigQuery datasets](https://docs.pypi.org/api/bigquery/) containing
  download statistics and distribution metadata. These datasets are separate
  from Warehouse's database and file storage.

## What happens when you delete

Deleting a file removes its record from the release and its listing in the
index. Other files in the release are unaffected. Deleting a release removes
the release and its file records; other releases in the project are unaffected.
Deleting a project removes the project and its releases and file records from
Warehouse, so the project is no longer listed in the index. Its name becomes
available for another PyPI user to register.

Index responses may be cached, so clients can temporarily see older listings.
Warehouse also records deletion actions in its journal.

These actions can break installations that depend on the deleted files or
versions. Deletion is permanent: PyPI administrators cannot restore a deleted
project, release, or file. PyPI also keeps a registry of used filenames, so a
deleted file cannot be uploaded again with the same filename, even if the
project is recreated. See [publishing troubleshooting](https://docs.pypi.org/publishing/troubleshooting/#why-am-i-getting-a-filename-or-contents-already-exists-or-filename-has-been-previously-used-error)
for details.

Removing a database record does not necessarily erase all copies of the file.
The deletion process does not itself remove distribution files from object
storage, and copies may exist in caches, mirrors, or users' own environments.
Do not rely on deletion to make a file or its contents inaccessible everywhere.

Some records also remain after deletion. For example, PyPI retains used
filenames to prevent their reuse, and rows in the public BigQuery distribution
metadata table are not removed when a release or project is deleted. Download
statistics are collected separately from the current project and file records.
See [BigQuery datasets](https://docs.pypi.org/api/bigquery/) for more information.

## Alternatives to deletion

For a broken or vulnerable release, consider [yanking](https://docs.pypi.org/project-management/yanking/) first.
Yanking tells installers to avoid a release in most circumstances while keeping
its files available for users who need them. To indicate that a project is no
longer maintained while keeping its existing releases installable, consider
[archiving the project](https://docs.pypi.org/project-management/archiving-projects/).
