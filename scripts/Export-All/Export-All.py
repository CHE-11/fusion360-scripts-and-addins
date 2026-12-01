"""
Export Fusion designs as an f3d archive, a STEP file, or both.

The destination mirrors the Data Panel: hub, project, then each folder under
that project's root. You can export every project or a chosen set. A design
that is already on disk is left alone, so a cancelled run can be started again.
Other cloud files are logged and skipped.
"""

import logging
import os
import re
import traceback

import adsk.core
import adsk.fusion

TITLE = 'Export All'
DESIGN_EXTENSIONS = ('f3d', 'f3z')
_INVALID_PATH_CHARS = re.compile(r'[<>:"/\\|?*]')


def run(context):
    app = adsk.core.Application.get()
    ui = app.userInterface
    try:
        formats = _ask_for_formats(ui)
        if not formats:
            return
        projects = _ask_for_projects(app, ui)
        if not projects:
            return
        _run_export(formats, projects)
    except Exception:
        ui.messageBox('Failed:\n{}'.format(traceback.format_exc()), TITLE)


def _run_export(formats, projects):
    app = adsk.core.Application.get()
    ui = app.userInterface
    try:
        output_path = _ask_for_output_path(ui)
        if output_path is None:
            return

        log = _start_log(output_path)
        log.info('Starting export to "%s" (%s)', output_path, ' and '.join(formats))
        for project in projects:
            log.info('Selected project "%s"', _project_label(project))

        progress = ui.createProgressDialog()
        progress.cancelButtonText = 'Cancel'
        progress.isBackgroundTranslucent = False
        progress.isCancelButtonShown = True
        try:
            issues, cancelled = _export_data(app, output_path, log, progress, formats, projects)
        finally:
            progress.hide()

        log.info('Done exporting')
        _finish(ui, issues, cancelled)
    except Exception:
        ui.messageBox('Failed:\n{}'.format(traceback.format_exc()), TITLE)


def _export_data(app, output_path, log, progress, formats, projects):
    issues = 0
    project_count = len(projects)
    progress.show(TITLE, 'Searching for files...', 0, 1, 0)

    for project_index, project in enumerate(projects):
        if progress.wasCancelled:
            log.info('The process was cancelled')
            return issues, True

        label = _project_label(project)
        log.info('Exporting project "%s"', label)
        progress.message = 'Project: {} of {}\n{}\nSearching for files...'.format(
            project_index + 1,
            project_count,
            label,
        )
        _pump_events()
        try:
            files = _files_in(project.rootFolder)
        except Exception:
            issues += 1
            log.exception('Could not list files in project "%s"', label)
            continue

        progress.minimumValue = 0
        progress.maximumValue = max(len(files), 1)
        progress.progressValue = 0

        if not files:
            log.info('No files to export for this project')
            continue

        for file_index, data_file in enumerate(files):
            if progress.wasCancelled:
                log.info('The process was cancelled')
                return issues, True

            progress.progressValue = file_index + 1
            progress.message = 'Project: {} of {}\n{}\n{}'.format(
                project_index + 1,
                project_count,
                label,
                data_file.name,
            )
            _pump_events()
            if progress.wasCancelled:
                log.info('The process was cancelled')
                return issues, True

            issues += _export_file(app, output_path, data_file, log, formats)

        log.info('Finished exporting project "%s"', label)

    return issues, False


def _export_file(app, output_path, data_file, log, formats):
    extension = (data_file.fileExtension or '').lower()
    if extension not in DESIGN_EXTENSIONS:
        log.info('Skipping "%s" (%s)', data_file.name, extension or 'no extension')
        return 0

    try:
        folder = _output_dir(output_path, data_file)
        os.makedirs(folder, exist_ok=True)
    except Exception:
        log.exception('Could not make a folder for "%s"', data_file.name)
        return 1

    base = _safe_name(data_file.name)
    f3d_path = os.path.join(folder, base + '.f3d')
    stp_path = os.path.join(folder, base + '.stp')
    need_f3d = 'f3d' in formats and not os.path.isfile(f3d_path)
    need_stp = 'stp' in formats and not os.path.isfile(stp_path)
    if not need_f3d and not need_stp:
        log.info('Already exported "%s"', data_file.name)
        return 0

    document = None
    opened_here = False
    issues = 0
    try:
        document, opened_here = _open_design(app, data_file)
        design = _fusion_design(document)
        if design is None:
            raise RuntimeError('Not a Fusion design')

        export_manager = design.exportManager
        if need_f3d:
            log.info('Writing "%s"', f3d_path)
            options = export_manager.createFusionArchiveExportOptions(f3d_path)
            if export_manager.execute(options) is False:
                raise RuntimeError('Fusion could not write the f3d')
        if need_stp:
            log.info('Writing "%s"', stp_path)
            options = export_manager.createSTEPExportOptions(stp_path, design.rootComponent)
            if export_manager.execute(options) is False:
                raise RuntimeError('Fusion could not write the STEP file')
        log.info('Finished exporting "%s"', data_file.name)
    except Exception:
        issues += 1
        log.exception('Failed while working on "%s"', data_file.name)
    finally:
        if opened_here and document is not None:
            try:
                document.close(False)
            except Exception:
                issues += 1
                log.exception('Failed to close "%s"', data_file.name)
    return issues


def _files_in(folder):
    files = list(_each(folder.dataFiles))
    for subfolder in _each(folder.dataFolders):
        files.extend(_files_in(subfolder))
    return files


def _output_dir(output_path, data_file):
    """Hub, project, and folders under the project root. The root folder's own name is the project."""
    parts = []
    seen = set()
    folder = data_file.parentFolder
    while folder is not None and not _is_project_root(folder):
        folder_id = _folder_id(folder)
        if folder_id in seen:
            break
        if folder_id:
            seen.add(folder_id)
        parts.append(_safe_name(folder.name))
        folder = folder.parentFolder
    parts.reverse()

    project = data_file.parentProject
    hub = project.parentHub
    return os.path.join(output_path, _safe_name(hub.name), _safe_name(project.name), *parts)


def _is_project_root(folder):
    try:
        if folder.isRoot:
            return True
    except Exception:
        pass
    return folder.parentFolder is None


def _folder_id(folder):
    try:
        return folder.id
    except Exception:
        return None


def _open_design(app, data_file):
    existing = _open_document(app, data_file)
    if existing is not None:
        existing.activate()
        return existing, False

    document = app.documents.open(data_file)
    if document is None:
        raise RuntimeError('Documents.open returned None')
    document.activate()
    return document, True


def _open_document(app, data_file):
    for document in _each(app.documents):
        try:
            open_file = document.dataFile
        except Exception:
            continue
        if open_file is not None and open_file.id == data_file.id:
            return document
    return None


def _fusion_design(document):
    fusion_document = adsk.fusion.FusionDocument.cast(document)
    if fusion_document is None:
        return None
    return fusion_document.design


def _ask_for_formats(ui):
    """A script cannot open another command dialog, so this is a typed choice."""
    while True:
        text, cancelled = ui.inputBox(
            'Fusion will be busy until the export finishes.\n\n'
            'Export f3d, stp, or both.',
            TITLE,
            'both',
        )
        if cancelled:
            return None
        formats = _formats_from_choice((text or '').strip().lower())
        if formats:
            return formats
        ui.messageBox('Enter f3d, stp, or both.', TITLE)


def _ask_for_projects(app, ui):
    projects, failures = _list_projects(app, ui)
    if projects is None:
        return None
    if failures:
        ui.messageBox(
            'Some hubs could not be listed:\n\n{}'.format('\n'.join(failures)),
            TITLE,
        )
    if not projects:
        ui.messageBox('No projects were found.', TITLE)
        return None

    count = len(projects)
    noun = 'project' if count == 1 else 'projects'
    answer = ui.messageBox(
        'Export all {} {}?'.format(count, noun),
        TITLE,
        adsk.core.MessageBoxButtonTypes.YesNoCancelButtonType,
    )
    if answer == adsk.core.DialogResults.DialogCancel:
        return None
    if answer == adsk.core.DialogResults.DialogYes:
        return projects
    return _ask_for_project_numbers(ui, projects)


def _list_projects(app, ui):
    progress = ui.createProgressDialog()
    progress.cancelButtonText = 'Cancel'
    progress.isBackgroundTranslucent = False
    progress.isCancelButtonShown = True
    hubs = app.data.dataHubs
    progress.show(TITLE, 'Looking for projects...', 0, max(hubs.count, 1), 0)
    projects = []
    failures = []
    try:
        for hub_index in range(hubs.count):
            if progress.wasCancelled:
                return None, []
            hub = hubs.item(hub_index)
            progress.progressValue = hub_index + 1
            progress.message = 'Looking for projects...\n{}'.format(hub.name)
            _pump_events()
            try:
                hub_projects = hub.dataProjects
            except Exception:
                failures.append(hub.name)
                continue
            projects.extend(_each(hub_projects))
    finally:
        progress.hide()
    return projects, failures


def _ask_for_project_numbers(ui, projects):
    lines = ['Enter project numbers, separated by commas.', '']
    for index, project in enumerate(projects, start=1):
        lines.append('{}. {}'.format(index, _project_label(project)))
    prompt = '\n'.join(lines)
    while True:
        text, cancelled = ui.inputBox(prompt, TITLE, '')
        if cancelled:
            return None
        selected, error = _parse_project_numbers(text, projects)
        if error:
            ui.messageBox(error, TITLE)
            continue
        return selected


def _parse_project_numbers(text, projects):
    parts = [part.strip() for part in (text or '').replace(';', ',').split(',') if part.strip()]
    if not parts:
        return None, 'Enter at least one project number.'
    selected = []
    seen = set()
    for part in parts:
        if not part.isdigit():
            return None, '"{}" is not a project number.'.format(part)
        number = int(part)
        if number < 1 or number > len(projects):
            return None, 'There is no project {}.'.format(number)
        if number in seen:
            continue
        seen.add(number)
        selected.append(projects[number - 1])
    return selected, None


def _project_label(project):
    try:
        hub_name = project.parentHub.name
    except Exception:
        hub_name = ''
    if hub_name:
        return '{} / {}'.format(hub_name, project.name)
    return project.name


def _formats_from_choice(selected):
    if selected == 'f3d':
        return ('f3d',)
    if selected == 'stp':
        return ('stp',)
    if selected == 'both':
        return ('f3d', 'stp')
    return None


def _ask_for_output_path(ui):
    dialog = ui.createFolderDialog()
    dialog.title = 'Where should we store this export?'
    if dialog.showDialog() != adsk.core.DialogResults.DialogOK:
        return None
    return dialog.folder


def _start_log(output_path):
    log = logging.getLogger('Export-All')
    for old_handler in list(log.handlers):
        old_handler.close()
        log.removeHandler(old_handler)
    log.setLevel(logging.INFO)
    log.propagate = False
    formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')

    output_handler = logging.FileHandler(os.path.join(output_path, 'output.log'), encoding='utf-8')
    output_handler.setLevel(logging.INFO)
    output_handler.setFormatter(formatter)
    log.addHandler(output_handler)

    error_handler = logging.FileHandler(os.path.join(output_path, 'errors.log'), encoding='utf-8')
    error_handler.setLevel(logging.ERROR)
    error_handler.setFormatter(formatter)
    log.addHandler(error_handler)
    return log


def _finish(ui, issues, cancelled):
    if cancelled:
        ui.messageBox('Cancelled.', TITLE)
    elif issues > 0:
        plural = 's' if issues > 1 else ''
        ui.messageBox(
            'The export ran into {} issue{}. Check errors.log in the export folder.'.format(issues, plural),
            TITLE,
        )
    else:
        ui.messageBox('Export finished.', TITLE)


def _safe_name(name):
    cleaned = _INVALID_PATH_CHARS.sub('_', name or '').strip().rstrip('.')
    return cleaned or 'untitled'


def _each(collection):
    for index in range(collection.count):
        yield collection.item(index)


def _pump_events():
    try:
        adsk.doEvents()
    except Exception:
        pass
