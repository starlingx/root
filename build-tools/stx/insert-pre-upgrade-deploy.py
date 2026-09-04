#!/usr/bin/env python3

# Copyright (C) 2026 Wind River Systems,Inc
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

#
# Extract the contents of an input ISO, add pre-upgrade-deploy content to it,
# then repackage it into a new ISO.
#
# The metapackage names are given with -m/--metapackage. If none are given, the
# list in pre-upgrade-deploy.inc, next to this script, is used.
#
# Given a list of metapackage names, this:
#   1. Mounts the input ISO read-only and rsyncs its contents to a writable
#      temporary directory.
#   2. Downloads the requested metapackage debs and their dependency debs from
#      the local aptly, and packs them into a "software.tar" tarball placed in
#      a new "pre-upgrade-deploy" directory inside the extracted ISO contents.
#   3. Repackages that directory into a new bootable ISO using mkisofs,
#      isohybrid and implantisomd5.
#
# Requires:
#   - a user with passwordless sudo access (for the loop mount)
#   - the rsync, mkisofs, isohybrid and implantisomd5 executables
#   - to be run inside the STX builder container (same as patch-builder), as it
#     relies on the local aptly and the FetchDebs infrastructure under
#     build-tools/stx/patch
#
# Caveats:
#   - This entire script was designed and tested with the assumption
#     that it would run inside the STX builder container.
#   - The STX builder container has true passwordless sudo.
#     Sudo is always called with --non-interactive,
#     so it never prompts for a password.
#   - Outside the builder container, cached (non-passwordless) sudo
#     credentials must outlast the ISO copy. If they expire, the unmount
#     after the copy fails, the script exits with an error, and the ISO
#     stays mounted at the mountpoint named in the error message.
#


import argparse
import glob
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import xml.etree.ElementTree as ET


# The metapackage download logic reuses the FetchDebs infrastructure that lives
# in the patch directory next to this script.
_PATCH_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "patch")
sys.path.insert(0, _PATCH_DIR)

# These modules require the STX builder container environment.
import constants  # noqa: E402
from apt_utils import get_apt_fetcher  # noqa: E402
from fetch_debs import FetchDebs  # noqa: E402
from metapackages import edit_metapackage  # noqa: E402


# === Logging === #

logger = logging.getLogger(__name__)

logging.basicConfig(level=logging.INFO,
                    format='[%(asctime)s - %(levelname)-7s]  %(message)s',
                    datefmt='%H:%M:%S')


# === Parameters === #

# Executables required to extract and repackage the ISO.
REQUIRED_EXECUTABLES = ["rsync", "mkisofs", "isohybrid", "implantisomd5"]

# Name of the directory added to the ISO to hold the pre-upgrade-deploy
# content.
PRE_UPGRADE_DEPLOY_DIRNAME = "pre-upgrade-deploy"

# Name of the tarball, placed inside PRE_UPGRADE_DEPLOY_DIRNAME, that holds the
# downloaded metapackage debs and their dependencies.
SOFTWARE_TARBALL_NAME = "software.tar"

# Directories inside the ISO that each hold a metadata XML file. The two files
# are expected to be identical and both receive the same changes.
METADATA_DIRNAMES = ["patches", "upgrades"]

# Name patterns of the metadata XML file (e.g. starlingx-26.10.0-metadata.xml).
METADATA_FILENAME_PATTERNS = ["starlingx-*-metadata.xml",
                              "WRCP-*-metadata.xml"]

# File, next to this script, that lists the metapackages to use when none are
# given on the command line.
DEFAULT_METAPACKAGES_LIST_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "pre-upgrade-deploy.inc")

# Prefix found in STX metapackage names
METAPACKAGE_NAME_PREFIX = "meta-"

# Tags used in the metadata XML. The metapackage names
# are recorded under a <pre_upgrade_deploy> element, each as a <pkg> item.
XML_PRE_UPGRADE_DEPLOY_TAG = "pre_upgrade_deploy"
XML_METAPACKAGE_ITEM_TAG = "pkg"

# Input ISO used when none is given on the command line.
DEFAULT_INPUT_ISO = "/localdisk/deploy/starlingx-intel-x86-64-cd.iso"

# Added before the file extension of the input ISO's name to build the default
# output ISO name (e.g. starlingx-intel-x86-64-cd-pud.iso).
OUTPUT_ISO_SUFFIX = "-pud"

# Some command outputs can be very long.
# Max length before replacing them with "<omitted>" in the log.
MAX_LOG_LENGTH = 2500

# Signals that make the script clean up (unmount the ISO, remove temporary
# directories and any partial output ISO) and exit. SIGKILL cannot be handled.
HANDLED_SIGNALS = [signal.SIGINT, signal.SIGTERM, signal.SIGHUP,
                   signal.SIGPIPE]

# Prefix of the unique directory, created under constants.LOADBUILD_ROOT for
# each run, that hosts the apt instance's config files and downloads.
APT_WORKSPACE_PREFIX = "pre_upgrade_deploy_workspace_"

# === Functions === #


class TerminationSignal(BaseException):
    """Raised from the signal handler when a handled signal is received.

    It derives from BaseException, like KeyboardInterrupt, so that the
    'except Exception' blocks in this script do not swallow it, while the
    'finally' blocks still run and perform the cleanup.
    """

    def __init__(self, signum: int):
        super().__init__(signum)
        self.signum = signum


def handle_signal(signum, frame) -> None:
    """Turn a termination signal into a TerminationSignal exception.

    By default SIGTERM, SIGHUP (and SIGPIPE, if not ignored) end the process
    immediately, without running any 'finally' block, which would leave the
    ISO mounted and the temporary directories behind. Raising an exception
    lets the normal cleanup run instead.

    Further handled signals are ignored once the first one arrives, so that
    they cannot interrupt the cleanup. Nothing is logged here, as logging
    from a signal handler can deadlock on the logging lock.
    """

    for handled in HANDLED_SIGNALS:
        signal.signal(handled, signal.SIG_IGN)

    raise TerminationSignal(signum)


def install_signal_handlers() -> None:
    """Make the handled signals trigger the script's cleanup."""

    for handled in HANDLED_SIGNALS:
        signal.signal(handled, handle_signal)


def log_message(label: str, text: str) -> str:
    """Organize log message to make it easier to read.

    If the message fits a single line, display it as so.
    If the message has multiple lines, better start on the next line in the log
    so that all message lines are aligned.
    """
    if "\n" in text.strip():
        return f"{label}\n\"{text}\""

    return f"{label}\"{text}\""


def run_command(cmd: list[str], ignore_errors: bool = False) -> str:
    """Execute a command.

    The command's stdout and stderr are logged at DEBUG level, so they are
    only shown when verbose (debug) logging is enabled.

    :param cmd: Args which compose the command to execute
    :param ignore_errors: Whether to ignore non-zero return codes or not

    :returns: Command execution stdout
    """

    logger.info(f"Running command: {cmd}")

    try:
        result = subprocess.run(args=cmd, capture_output=True, text=True)
    except FileNotFoundError as e:
        raise FileNotFoundError(
            f"Command not available. Please install it: {cmd[0]}") from e

    if result.returncode != 0:
        logger.error(log_message(" - stdout: ", result.stdout))
        logger.error(log_message(" - stderr: ", result.stderr))
        logger.error(f"RC: {result.returncode}")
        if not ignore_errors:
            raise RuntimeError(
                f"Command failed (rc={result.returncode}): {cmd}")
        else:
            logger.warning("Command resulted in non-zero return code!")

    if len(result.stdout) > MAX_LOG_LENGTH:
        output = "<omitted_large_output>"
    else:
        output = result.stdout

    logger.debug(log_message(" - stdout: ", output))
    logger.debug(log_message(" - stderr: ", result.stderr))

    return result.stdout


def cleanup(*paths: str) -> dict[str, Exception]:
    """Assert a list of files and/or directories is absent from disk.

    Blank paths (such as None or empty strings) and paths that do not exist
    are skipped.

    :returns: Dict of failed removals, mapping path to exception object
    """

    failed_removals = {}

    for path in paths:
        if not path:
            continue

        try:
            shutil.rmtree(path)
            logger.info(f"Cleanup: removed {path}")
        except FileNotFoundError:
            pass
        except Exception as e:
            failed_removals.update({path: e})

    return failed_removals


def check_required_executables() -> None:
    """Verify that all executables needed to repackage the ISO are available.

    :raises FileNotFoundError: If any required executable is missing
    """

    for exe in REQUIRED_EXECUTABLES:
        if shutil.which(exe) is None:
            raise FileNotFoundError(f"Required executable not found: {exe}")


def check_sudo_access() -> None:
    """Verify that sudo can be used non-interactively.

    The loop mount and unmount steps are run via sudo, always with
    --non-interactive so that sudo never prompts for a password. This checks
    up front that sudo is available and usable without a password, so the
    script fails early with a clear message instead of partway through.

    :raises PermissionError: If sudo access is not available
    """

    if shutil.which("sudo") is None:
        raise PermissionError(
            "sudo not found. It is required to mount the ISO.")

    # 'sudo --non-interactive true' succeeds only if sudo can run without
    # prompting for a password (valid cached credentials or NOPASSWD).
    result = subprocess.run(["sudo", "--non-interactive", "true"],
                            capture_output=True, text=True)
    if result.returncode != 0:
        raise PermissionError(
            "sudo access is required to mount the ISO. Run a command such as "
            "'sudo -v' first to cache your credentials, then re-run.")


def get_iso_label_from_isolinux_cfg(isolinux_cfg_path: str) -> str:
    """Get ISO label from isolinux.cfg file.

    Open isolinux.cfg file, do a regex search for 'instiso=<value>'
    (where <value> is composed by any amount of chars, numbers and dashes)
    and return the first match for <value>.

    :param isolinux_cfg_path: Full path name to isolinux.cfg file

    :returns: First match for the instiso label value
    """

    logger.info("Getting ISO label...")
    logger.info(f" - isolinux.cfg path: {isolinux_cfg_path}")

    try:
        with open(isolinux_cfg_path, mode="r", encoding="utf-8") as file:
            content = file.read()
    except Exception:
        logger.error("Could not read contents from isolinux.cfg")
        raise

    # Match "instiso=" and a value composed of chars, numbers and dashes
    try:
        first_key_value_match = re.findall(pattern=r"instiso=[\w-]+",
                                           string=content)[0]
    except IndexError:
        # Regex search returned no matches. Label not in file.
        raise ValueError("Could not find ISO label in isolinux.cfg")

    # Remove the "instiso=" part
    iso_label = first_key_value_match[8:]

    logger.info(f"ISO label: {iso_label}")

    return iso_label


def mount_iso(iso: str, mountpoint: str) -> None:
    """Mount an ISO on a directory.

    :param iso: ISO path
    :param mountpoint: Path to a directory in which to mount the ISO
    """

    logger.info("Mounting ISO...")
    logger.info(f" - ISO: {iso}")
    logger.info(f" - Mountpoint: {mountpoint}")

    cmd = ["sudo", "--non-interactive",
           "mount", "-o", "ro,loop", iso, mountpoint]
    run_command(cmd)


def unmount_iso(mountpoint: str) -> None:
    """Unmount ISO from mountpoint.

    :param mountpoint: Path to directory where an ISO is mounted

    :raises RuntimeError: If the ISO could not be unmounted
    """

    logger.info("Un-mounting ISO...")
    logger.info(f" - Mountpoint: {mountpoint}")

    cmd = ["sudo", "--non-interactive", "umount", mountpoint]
    try:
        run_command(cmd)
    except Exception as e:
        raise RuntimeError(
            f"Failed to unmount {mountpoint}. The ISO may still be mounted "
            f"and need to be unmounted manually.") from e


def extract_iso(iso_path: str, dest_dir: str) -> None:
    """Extract the contents of an ISO to a writable directory.

    Mount the ISO, rsync its contents into :dest_dir:, then unmount
    the ISO as soon as the copy is done. The extracted contents are made
    writable by rsync.

    :param iso_path: Path to the input ISO
    :param dest_dir: Directory to extract the ISO contents into

    :raises RuntimeError: If the ISO could not be unmounted after the copy
    """

    mount_tempdir = tempfile.mkdtemp(prefix="mount_tempdir_")
    unmount_error = None

    try:
        mount_iso(iso_path, mount_tempdir)

        logger.info(f"Copying ISO contents to {dest_dir}...")

        # The trailing slash on the source is required so that rsync copies the
        # directory contents rather than the directory itself.
        # --chmod=u+w makes the copied files and dirs writable as they are
        # created (ISO 9660 contents are read-only), so later steps can edit
        # the tree and cleanup can remove it even if the copy fails midway.
        # Owner/group are not preserved: rsync runs as the current (non-root)
        # user, and the files must belong to that user so they can be edited.
        cmd = ["rsync", "-a", "--no-owner", "--no-group", "--chmod=u+w",
               f"{mount_tempdir}/", dest_dir]
        run_command(cmd)

    except Exception:
        logger.error("Failed to extract ISO contents")
        raise

    finally:
        # Check if the mount call was successful
        if os.path.ismount(mount_tempdir):
            try:
                unmount_iso(mount_tempdir)
            except RuntimeError as e:
                # Do not raise from inside a 'finally' block. If an exception
                # is already propagating (e.g. rsync failed, or a termination
                # signal was received), raising here would replace it and
                # hide the original cause. Log the failure and keep it in
                # 'unmount_error'; it is raised after this block, but only
                # when the copy itself succeeded.
                logger.error(str(e))
                unmount_error = e

        try:
            os.rmdir(mount_tempdir)
        except OSError:
            logger.warning(f"Failed to remove mountpoint {mount_tempdir}")

    # Only reached if the mount and copy both succeeded.
    if unmount_error is not None:
        # A failed unmount leaves the ISO mounted, so it is fatal.
        raise unmount_error


def create_iso(iso_contents_dir: str, iso_label: str,
               output_iso_path: str) -> None:
    """Create a new ISO from a directory of contents.

    Use mkisofs with specific parameters to create an ISO, use
    'isohybrid --uefi' to make the ISO "EFI bootable" and, lastly, use
    'implantisomd5' to implant md5sum into the ISO.

    :param iso_contents_dir: Path to dir containing files to include in the ISO
    :param iso_label: Value to use as Volume ID
    :param output_iso_path: Path for the output ISO
    """

    logger.info("Generating output ISO...")
    logger.info(f" - ISO label: {iso_label}")

    try:
        # The parameters are so that the ISO is created with an eltorito header
        # and with ISO 9660 format.
        cmd = ["mkisofs",
               "-o", output_iso_path,
               "-A", iso_label,
               "-V", iso_label,
               "-U", "-J",
               "-joliet-long",
               "-r",
               "-iso-level", "2",
               "-b", "isolinux/isolinux.bin",
               "-c", "isolinux/boot.cat",
               "-no-emul-boot",
               "-boot-load-size", "4",
               "-boot-info-table",
               "-eltorito-alt-boot",
               "-efi-boot", "efi.img",
               "-no-emul-boot",
               iso_contents_dir]
        run_command(cmd)

        logger.info("Making output ISO EFI bootable...")
        cmd = ["isohybrid", "--uefi", output_iso_path]
        run_command(cmd)

        logger.info("Implanting new checksum (required for ISO9660 image)...")
        cmd = ["implantisomd5", output_iso_path]
        run_command(cmd)
    except BaseException:
        # Any of the steps above, or a termination signal, can leave a
        # truncated or partially-built ISO on disk. Remove it so a later run
        # does not pick up a corrupt file (and does not trip the "output
        # already exists" check).
        logger.error(
            f"ISO creation failed; removing partial output {output_iso_path}")
        try:
            os.remove(output_iso_path)
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning(
                f"Could not remove partial output {output_iso_path}")
        raise

    logger.info(f"Output ISO: {output_iso_path}")


def download_metapackage_debs(metapackages: list[str], apt_workspace: str):
    """Download the requested metapackages and their dependencies from aptly.

    Reuses the FetchDebs infrastructure from build-tools/stx/patch. For each
    requested metapackage, the metapackage deb itself and each of its
    dependency debs are downloaded into the apt fetcher's binary download dir.
    Dependencies on other metapackages (names starting with
    METAPACKAGE_NAME_PREFIX) are not downloaded, so a metapackage that is only
    needed as a dependency must also be requested explicitly.

    :param metapackages: Names of the metapackages to download
    :param apt_workspace: Directory in which to host the apt instance's
        config files and downloads. Its contents are replaced.

    :returns: The FetchDebs instance used for the download. Its
        apt_fetcher.binary_downloads_dir holds the downloaded deb files.

    :raises ValueError: If a requested metapackage is not available in aptly
    """

    logger.info(f"Requested metapackages: {metapackages}")

    fetch_debs = FetchDebs(apt_fetcher=get_apt_fetcher(apt_workspace))

    # fetch_debs.metapackage_info maps each metapackage available in aptly to a
    # list of (dep_name, dep_version) tuples.
    available = fetch_debs.metapackage_info

    unknown = [mp for mp in metapackages if mp not in available]
    if unknown:
        raise ValueError(
            f"Requested metapackages not available in aptly: {unknown}. "
            f"Available metapackages: {sorted(available.keys())}")

    # Build the download selection: each metapackage plus each of its deps.
    # binaries_to_download maps pkg name -> version ("" means fetch latest).
    for metapackage in metapackages:
        # The metapackage deb itself; no specific version required.
        fetch_debs.binaries_to_download[metapackage] = ""

        for dep_name, dep_version in available[metapackage]:
            # Dependencies on other metapackages are not downloaded. Only the
            # metapackages explicitly requested by the user are included.
            if dep_name.startswith(METAPACKAGE_NAME_PREFIX):
                logger.info(f"Not downloading metapackage dependency "
                            f"{dep_name} of {metapackage}")
                continue

            fetch_debs.binaries_to_download[dep_name] = dep_version or ""

    logger.info(
        f"Downloading {len(fetch_debs.binaries_to_download)} debs "
        "(metapackages + dependencies) from aptly...")

    # binaries_to_download is already populated, so download() skips its own
    # identify_* pre-processing and just fetches what we selected.
    fetch_debs.download()

    return fetch_debs


def edit_downloaded_metapackages(fetch_debs) -> None:
    """Pin dependency versions in each downloaded metapackage deb.

    Any metapackage dependency that does not already specify a version is
    edited to require the latest version available in aptly. This is required
    because the STX runtime needs every metapackage dependency to have a fixed
    version. Dependencies that already declare a version, and dependencies on
    other metapackages, are left unchanged.

    Reuses metapackages.edit_metapackage from build-tools/stx/patch, which
    resolves the latest versions from the same apt fetcher used to download.

    :param fetch_debs: The FetchDebs instance returned by
        download_metapackage_debs
    """

    debs_dir = fetch_debs.apt_fetcher.binary_downloads_dir

    metapackage_debs = sorted(
        f for f in os.listdir(debs_dir)
        if f.startswith(constants.METAPACKAGE_NAME_PREFIX)
        and f.endswith(".deb"))

    logger.info(
        f"Pinning dependency versions in {len(metapackage_debs)} "
        "metapackage debs...")

    for deb in metapackage_debs:
        logger.info(f"Editing metapackage deb: {deb}")
        # target_dependencies=None => fill versions for ALL unversioned deps.
        # target_version=None => do not bump/rename the metapackage version.
        edit_metapackage(
            apt_fetcher=fetch_debs.apt_fetcher,
            metapackage_deb_path=os.path.join(debs_dir, deb),
            target_dependencies=None,
            target_version=None)


def find_metadata_files(iso_contents_dir: str) -> list[str]:
    """Find the metadata files in the ISO's METADATA_DIRNAMES directories.

    Each directory in METADATA_DIRNAMES is expected to contain exactly one
    file matching METADATA_FILENAME_PATTERNS. If the files differ in content
    a warning is logged, since they are expected to be identical.

    :param iso_contents_dir: Path to the extracted ISO contents

    :returns: Paths to the metadata files, one per directory

    :raises FileNotFoundError: If a directory has no metadata file
    :raises ValueError: If a directory has more than one metadata file
    """

    metadata_paths = []
    for dirname in METADATA_DIRNAMES:
        directory = os.path.join(iso_contents_dir, dirname)

        matches = sorted(
            path
            for pattern in METADATA_FILENAME_PATTERNS
            for path in glob.glob(os.path.join(directory, pattern)))

        if not matches:
            raise FileNotFoundError(
                f"No metadata file {METADATA_FILENAME_PATTERNS} "
                f"found in {directory}")
        if len(matches) > 1:
            raise ValueError(
                f"Expected a single metadata file in {directory}, "
                f"found {len(matches)}: {matches}")

        logger.info(f"Metadata file: {matches[0]}")
        metadata_paths.append(matches[0])

    contents = set()
    for path in metadata_paths:
        with open(path, "rb") as file:
            contents.add(file.read())
    if len(contents) > 1:
        logger.warning(
            f"The metadata files are expected to be identical but differ: "
            f"{metadata_paths}")

    return metadata_paths


def update_metadata_with_metapackages(metadata_path: str,
                                       metapackages: list[str]) -> None:
    """Record the metapackage names in a metadata file.

    The <pre_upgrade_deploy> list of the XML is set to the given metapackage
    names (with the 'meta-' prefix stripped, matching the STX patch tooling).

    An existing <pre_upgrade_deploy> element (e.g. the input ISO already had
    pre-upgrade-deploy content added) is replaced and a warning is logged;
    otherwise a new one is appended to the root element.

    :param metadata_path: Path to the metadata file to update
    :param metapackages: Names of the metapackages to record
    """

    # Strip the 'meta-' prefix
    pkg_names = sorted(
        mp[len(METAPACKAGE_NAME_PREFIX):]
        if mp.startswith(METAPACKAGE_NAME_PREFIX) else mp
        for mp in metapackages)

    metadata_label = os.path.join(
        os.path.basename(os.path.dirname(metadata_path)),
        os.path.basename(metadata_path))

    tree = ET.parse(metadata_path)
    root = tree.getroot()

    existing = root.find(XML_PRE_UPGRADE_DEPLOY_TAG)
    if existing is not None:
        old_names = [item.text for item in
                     existing.findall(XML_METAPACKAGE_ITEM_TAG)]
        logger.warning(
            f"{metadata_label} already has a "
            f"<{XML_PRE_UPGRADE_DEPLOY_TAG}> list {old_names}. "
            f"Replacing it with {pkg_names}.")
        root.remove(existing)

    pre_upgrade_deploy_element = ET.SubElement(root,
                                               XML_PRE_UPGRADE_DEPLOY_TAG)
    for pkg_name in pkg_names:
        item = ET.SubElement(pre_upgrade_deploy_element,
                             XML_METAPACKAGE_ITEM_TAG)
        item.text = pkg_name

    logger.info(
        f"Recording metapackages {pkg_names} under "
        f"<{XML_PRE_UPGRADE_DEPLOY_TAG}> in "
        f"{metadata_label}")

    ET.indent(tree, space="  ")
    tree.write(metadata_path, xml_declaration=False, encoding="utf-8")


def build_software_tarball(debs_dir: str, tarball_path: str) -> None:
    """Pack every deb in :debs_dir: into a flat tarball at :tarball_path:.

    Follows the same convention as the STX patch builder: each deb is added to
    the archive by its basename, with no enclosing directory.

    :param debs_dir: Directory containing the downloaded deb files
    :param tarball_path: Path of the tarball to create
    """

    debs = sorted(f for f in os.listdir(debs_dir) if f.endswith(".deb"))
    if not debs:
        raise RuntimeError(f"No deb files found to pack in {debs_dir}")

    logger.info(f"Creating {tarball_path} with {len(debs)} debs...")
    with tarfile.open(tarball_path, "w") as software_tar:
        for deb in debs:
            logger.info(f"Adding to {SOFTWARE_TARBALL_NAME}: {deb}")
            software_tar.add(os.path.join(debs_dir, deb), arcname=deb)


# TODO: Once metapackage dep version pinning is implemented on the build pkgs
# step, it must be removed from here.
def add_pre_upgrade_deploy(iso_contents_dir: str,
                           metapackages: list[str],
                           metadata_paths: list[str],
                           apt_workspace: str) -> None:
    """Add the pre-upgrade-deploy content to the extracted ISO contents.

    Downloads the requested metapackages and their dependencies, packs them
    into a software tarball, and places it in a new pre-upgrade-deploy
    directory inside :iso_contents_dir:.

    :param iso_contents_dir: Path to the extracted (writable) ISO contents
    :param metapackages: Names of the metapackages to download
    :param metadata_paths: Metadata files in which to record the metapackages
    :param apt_workspace: Directory in which to host the apt instance's
        config files and downloads
    """

    fetch_debs = download_metapackage_debs(metapackages, apt_workspace)

    # Pin latest dep versions in the metapackage debs before packing them.
    edit_downloaded_metapackages(fetch_debs)

    debs_dir = fetch_debs.apt_fetcher.binary_downloads_dir

    pre_upgrade_deploy_dir = os.path.join(iso_contents_dir,
                                          PRE_UPGRADE_DEPLOY_DIRNAME)
    tarball_path = os.path.join(pre_upgrade_deploy_dir, SOFTWARE_TARBALL_NAME)
    if os.path.exists(tarball_path):
        logger.warning(
            f"Input ISO already has {PRE_UPGRADE_DEPLOY_DIRNAME}/"
            f"{SOFTWARE_TARBALL_NAME}. Replacing it.")
        os.remove(tarball_path)
    os.makedirs(pre_upgrade_deploy_dir, exist_ok=True)
    build_software_tarball(debs_dir, tarball_path)

    for metadata_path in metadata_paths:
        update_metadata_with_metapackages(metadata_path, metapackages)

    logger.info(
        f"Added pre-upgrade-deploy content to {pre_upgrade_deploy_dir}")


def read_metapackages_list_file(path: str) -> list[str]:
    """Read metapackage names from a file.

    The file has at most one metapackage name per line;
    whitespace around the names is ignored;
    anything from a '#' character to the end of the line is a comment;
    and lines left empty are skipped.

    :param path: Path to the file listing the metapackages

    :returns: The metapackage names, in the order they appear in the file

    :raises OSError: If the file cannot be read
    """

    names = []
    with open(path, mode="r", encoding="utf-8") as file:
        for line in file:
            name = line.split("#", 1)[0].strip()
            if name:
                names.append(name)

    return names


def parse_args() -> argparse.Namespace:
    """Parse command line arguments."""

    parser = argparse.ArgumentParser(
        description="Extract the contents of an ISO, add pre-upgrade-deploy "
                    "content (metapackage debs and their dependencies), then "
                    "repackage it into a new ISO.",
        epilog="Unless metapackages are given with -m/--metapackage, the "
               "list of metapackages is taken from "
               f"{DEFAULT_METAPACKAGES_LIST_FILE}")
    parser.add_argument(
        "-i", "--input-iso", default=DEFAULT_INPUT_ISO,
        help="Path to the input ISO file. "
             f"[default: {DEFAULT_INPUT_ISO}]")
    parser.add_argument(
        "-m", "--metapackage", dest="metapackages", metavar="METAPACKAGE",
        action="append",
        help="Name of a metapackage to include in the pre-upgrade-deploy "
             "content. Accepts a comma-separated list (e.g. -m meta-a,meta-b) "
             "and may also be repeated to specify multiple metapackages. "
             "If not provided, the metapackages listed in "
             f"{os.path.basename(DEFAULT_METAPACKAGES_LIST_FILE)} "
             "(next to this script) are used.")
    parser.add_argument(
        "-o", "--output-iso",
        help="Path for the new ISO file. Must not already exist. "
             "[default: the input ISO's path with "
             f"'{OUTPUT_ISO_SUFFIX}' added before the file extension]")
    parser.add_argument(
        "-v", "--verbose", action="store_true",
        help="Enable debug logging, including the stdout/stderr of the "
             "executed commands.")

    args = parser.parse_args()

    if args.metapackages:
        # Split comma-separated values (ignoring surrounding whitespace and
        # empty items).
        args.metapackages_source = "command line"
        names = [name.strip()
                 for value in args.metapackages
                 for name in value.split(",")]
    else:
        args.metapackages_source = DEFAULT_METAPACKAGES_LIST_FILE
        try:
            names = read_metapackages_list_file(DEFAULT_METAPACKAGES_LIST_FILE)
        except OSError as e:
            parser.error(
                "no metapackages given with -m/--metapackage and the default "
                f"list could not be read: {e}")

    # Add the metapackage prefix to names that lack it, and remove duplicates,
    # keeping the order given. The prefix is added before removing duplicates
    # so that "foo" and "meta-foo" count as the same metapackage.
    names = [name if name.startswith(METAPACKAGE_NAME_PREFIX)
             else METAPACKAGE_NAME_PREFIX + name
             for name in names if name]
    args.metapackages = list(dict.fromkeys(names))
    if not args.metapackages:
        parser.error(
            f"no metapackage names found (source: {args.metapackages_source})")

    return args


def main() -> int:
    """Run the script.

    :returns: The process exit code: 0 on success, 1 if the run succeeded but
        a temporary file or directory could not be removed.
    """

    args = parse_args()

    install_signal_handlers()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    check_sudo_access()
    check_required_executables()

    input_iso = os.path.abspath(args.input_iso)
    if not os.path.isfile(input_iso):
        raise FileNotFoundError(f"Input ISO not found: {input_iso}")

    if args.output_iso:
        output_iso = os.path.abspath(args.output_iso)
    else:
        # Same directory and name as the input ISO, with the suffix added
        # before the file extension.
        root, extension = os.path.splitext(input_iso)
        output_iso = f"{root}{OUTPUT_ISO_SUFFIX}{extension}"

    if os.path.exists(output_iso):
        raise FileExistsError(f"Output ISO already exists: {output_iso}")

    output_dir = os.path.dirname(output_iso)
    if not os.path.isdir(output_dir):
        raise FileNotFoundError(
            f"Output directory does not exist: {output_dir}")
    if not os.access(output_dir, os.W_OK | os.X_OK):
        raise PermissionError(
            f"Output directory is not writable: {output_dir}")

    logger.info("Parameters:")
    logger.info(f" - Input ISO: {input_iso}")
    logger.info(f" - Metapackages: {args.metapackages} "
                f"(source: {args.metapackages_source})")
    logger.info(f" - Output ISO: {output_iso}")

    build_tempdir = None
    apt_workspace = None
    try:
        build_tempdir = tempfile.mkdtemp(prefix="iso_contents_")

        # A unique apt workspace per run, so that concurrent runs (and
        # patch-builder) never delete each other's downloads.
        os.makedirs(constants.LOADBUILD_ROOT, exist_ok=True)
        apt_workspace = tempfile.mkdtemp(prefix=APT_WORKSPACE_PREFIX,
                                         dir=constants.LOADBUILD_ROOT)

        extract_iso(input_iso, build_tempdir)

        # Validate what the ISO must provide before the slow download step.
        isolinux_cfg = os.path.join(build_tempdir, "isolinux",
                                    "isolinux.cfg")
        iso_label = get_iso_label_from_isolinux_cfg(isolinux_cfg)
        metadata_paths = find_metadata_files(build_tempdir)

        add_pre_upgrade_deploy(build_tempdir, args.metapackages,
                               metadata_paths, apt_workspace)

        create_iso(build_tempdir, iso_label, output_iso)
        logger.info(f"Created new ISO: {output_iso}")
    finally:
        failed_removals = cleanup(build_tempdir, apt_workspace)

        for path, exception in failed_removals.items():
            logger.error(f"Failed cleanup of '{path}': {exception}")

    if failed_removals:
        return 1

    return 0


if __name__ == "__main__":
    try:
        exit_code = main()
    except TerminationSignal as e:
        # Cleanup already ran in the 'finally' blocks while this propagated.
        signal_name = signal.Signals(e.signum).name
        logger.error(f"Interrupted by {signal_name}. Cleanup done.")
        exit_code = 128 + e.signum

    sys.exit(exit_code)
