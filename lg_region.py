#!/usr/bin/env python3
"""LG Region Console. Python 3.9+, OpenSSH. See README.md."""
import argparse
import datetime
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import uuid

# Uses the public lowlevelstorage protocol documented by lennylxx/lg-geolock-bypass
# and the NVRAM-only recovery approach documented by meglory/lg-geolock-bypass.
REMOTE = r'''
var Module = require('module'), originalLoad = Module._load;
function noop() {}
function logger() { return {log:noop, info:noop, warning:noop, error:noop}; }
Module._load = function(name) {
  if (name === 'pmloglib') return {log:noop, info:noop, warning:noop,
    error:noop, Console:logger, Context:logger};
  return originalLoad.apply(this, arguments);
};
var pb = require('palmbus'), handle;
try { handle = new pb.Handle(''); }
catch (err) { handle = new pb.Handle('', true); }
var request = REQUEST;
var timer = setTimeout(function() { finish({error:'Luna timeout'}, 1); }, 8000);
function finish(result, code) {
  clearTimeout(timer);
  console.log('LGRC_JSON=' + JSON.stringify(result));
  process.exit(code || 0);
}
function call(service, data, next) {
  handle.call('luna://' + service, JSON.stringify(data)).on('response', function(msg) {
    try {
      var response = JSON.parse(msg.payload());
      if (response.returnValue !== true) throw new Error(JSON.stringify(response));
      next(response);
    } catch (err) { finish({error:String(err)}, 1); }
  });
}
function area(next) {
  call('com.webos.service.lowlevelstorage/getData',
    {dbgroups:[{dbid:'factory',items:['contiArea2All']}]}, function(r) {
      var raw = r.dbgroups[0].items.contiArea2All;
      if (!/^\d+$/.test(String(raw))) throw new Error('Invalid area value');
      var value = Number(raw);
      if (value > 65535) throw new Error('Area out of range');
      next(value);
    });
}
if (request.action === 'read') area(function(v) { finish({area:v}); });
else if (request.action === 'identity') {
  call('com.webos.service.tv.systemproperty/getSystemInfo',
    {keys:['modelName','firmwareVersion','sdkVersion']}, function(r) { finish(r); });
} else if (request.action === 'layers') {
  call('com.webos.service.config/getConfigs', {configNames:[
    'tv.model.languageCountrySel','tv.model.hwSettingGroup','tv.model.continentIndx']},
    function(r) { finish(r); });
} else if (request.action === 'settings') {
  call('com.webos.service.settings/getSystemSettings',
    {category:'option',keys:['country','smartServiceCountryCode3','localeCountryGroup']},
    function(r) { finish(r); });
} else if (request.action === 'set') {
  area(function(current) {
    if (current !== request.expected) return finish({error:'Region changed since backup'}, 1);
    call('com.webos.service.lowlevelstorage/setData',
      {dbgroups:[{dbid:'factory',items:{contiArea2All:String(request.target)}}]}, function() {
        area(function(actual) {
          finish({area:actual, verified:actual === request.target}, actual === request.target ? 0 : 1);
        });
      });
  });
} else if (request.action === 'reboot') {
  call('com.webos.service.sleep/shutdown/machineReboot', {reason:'remoteKey'},
    function(r) { finish(r); });
} else finish({error:'Unknown action'}, 1);
'''

# Reports are specific to these model/firmware combinations, not entire series.
REPORTS = {
    'OLED77C5PUA': '33.30.97', 'OLED55C5PCA': '43.21.96',
    'OLED55C56LA': '33.31.68', 'OLED42C6PCA': '43.11.71',
    'OLED55G33LA': '23.20.54 (root)', 'OLED65C1PCB': '03.53.45',
    'OLED55G16LA': '?', 'OLED55CS6LA': '?', '65QNED813RE': '33.31.75',
    '55QNED863QA': '04.60.92', '55QNED85ACA': '43.22.72',
}
PRESETS = {3122:'ЕС, аппаратная группа EU', 19461:'ЕС, аппаратная группа KR',
           22282:'США, аппаратная группа US', 13741:'Китай, группа CN/HK',
           13869:'Гонконг, группа CN/HK'}


def area_code(value):
    if not re.fullmatch(r'[0-9]{1,5}', str(value)) or int(value) > 65535:
        raise ValueError('Код региона должен быть целым числом 0–65535')
    return int(value)


def decode(value):
    return {'continentIdx':value & 127, 'languageCountry':(value >> 7) & 31,
            'hwSettingGroup':(value >> 12) & 15}


def save_json(path, data):
    with path.open('x', encoding='utf-8') as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())


class Console:
    def __init__(self, args):
        self.args = args
        self.root = args.data.expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.session = self.root / ('session-' + uuid.uuid4().hex + '.jsonl')
        self.target = f'{args.host}:{args.port}'

    def log(self, event, **data):
        record = {'time':datetime.datetime.now(datetime.timezone.utc).isoformat(),
                  'event':event, 'tv':self.target, **data}
        with self.session.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + '\n')

    def rpc(self, action, **params):
        source = REMOTE.replace('REQUEST', json.dumps({'action':action, **params}))
        command = ['ssh', '-T', '-i', str(self.args.key.expanduser().resolve()),
                   '-p', str(self.args.port), '-o', 'ConnectTimeout=10',
                   '-o', 'ServerAliveInterval=5', '-o', 'ServerAliveCountMax=2',
                   '-o', 'StrictHostKeyChecking=ask',
                   '-o', 'UserKnownHostsFile=' + str(self.root / 'known_hosts'),
                   '-o', 'HostKeyAlgorithms=+ssh-rsa',
                   '-o', 'PubkeyAcceptedAlgorithms=+ssh-rsa',
                   'prisoner@' + self.args.host,
                   'NODE_PATH=/usr/lib/node_modules:/usr/lib/nodejs node -e ' + shlex.quote(source)]
        self.log('request', action=action, params=params)
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=90)
        except subprocess.TimeoutExpired as exc:
            self.log('timeout', action=action)
            raise RuntimeError('SSH timeout. При записи результат неизвестен. Сначала перечитайте регион.') from exc
        # Escape control characters when displaying remote text in a terminal.
        self.log('response', action=action, status=result.returncode,
                 stdout=result.stdout, stderr=result.stderr)
        replies = [line[10:] for line in result.stdout.splitlines() if line.startswith('LGRC_JSON=')]
        if result.returncode or not replies:
            raise RuntimeError('Ошибка SSH/Luna. Подробности в ' + str(self.session) + '\n' +
                               repr((result.stderr or result.stdout)[-1200:]))
        reply = json.loads(replies[-1])
        if 'error' in reply:
            raise RuntimeError(str(reply['error']))
        return reply

    def snapshot(self):
        current = area_code(self.rpc('read')['area'])
        result = {'schema':1, 'tv':self.target, 'area':current, 'decoded':decode(current)}
        for action in ('identity', 'layers', 'settings'):
            try:
                result[action] = self.rpc(action)
            except RuntimeError as err:
                result[action] = {'unavailable':str(err)}
        return result

    def backup(self, snapshot):
        path = self.root / ('backup-' + uuid.uuid4().hex + '.json')
        save_json(path, snapshot)
        self.log('backup', path=str(path), area=snapshot['area'])
        print('Сохранён исходный код региона и диагностика', path)
        return path

    def change(self, target, restore=None):
        target = area_code(target)
        # Serializes writes from this installation. A remote precondition also checks current area.
        lock = self.root / 'write.lock'
        try:
            lock.mkdir()
        except FileExistsError:
            raise RuntimeError('Есть write.lock. Завершите другую запись. После аварии удалите его вручную.')
        try:
            current = self.snapshot()
            if restore and restore.get('tv') != self.target:
                raise ValueError('Бэкап относится к другому адресу/порту телевизора')
            if current['area'] == target:
                print('Этот код уже установлен.')
                return
            self.backup(current)
            print('Текущий регион', current['area'], decode(current['area']))
            print('Новый регион   ', target, decode(target))
            if decode(current['area'])['hwSettingGroup'] != decode(target)['hwSettingGroup']:
                print('ВНИМАНИЕ — меняется аппаратная группа. Проверьте код для своей модели.')
            phrase = f'WRITE {current["area"]} {target}'
            if input(f'Для записи введите {phrase}\n> ').strip() != phrase:
                print('Отменено.')
                return
            try:
                self.rpc('set', expected=current['area'], target=target)
            except (RuntimeError, ValueError):
                print('Результат записи требует проверки. Перечитайте регион перед повтором.')
                raise
            print('NVRAM прочитан повторно, код совпадает. Перезагрузите ТВ и проверьте страну и приложения.')
            print('configd и настройки страны пересоздаются телевизором. Если остались прежними, сохраните диагностику.')
        finally:
            lock.rmdir()

    def menu(self):
        while True:
            print('\nLG Region Console\n1  Диагностика\n2  Сохранить исходный регион\n'
                  '3  Изменить регион\n4  Восстановить код из бэкапа\n5  Перезагрузить ТВ\n'
                  '6  Отчёты по моделям\n0  Выход')
            choice = input('> ').strip()
            try:
                if choice == '0':
                    return
                if choice == '1':
                    data = self.snapshot()
                    print(json.dumps(data, ensure_ascii=True, indent=2))
                    print('Чтение NVRAM доступно. Возможность записи проверяется только при выполнении операции.')
                elif choice == '2':
                    self.backup(self.snapshot())
                elif choice == '3':
                    for code, name in PRESETS.items():
                        print(code, name)
                    print('Код выбирается по модели и аппаратной группе. Можно ввести свой.')
                    self.change(input('Код > '))
                elif choice == '4':
                    path = Path(input('Путь к backup JSON > ')).expanduser()
                    saved = json.loads(path.read_text(encoding='utf-8'))
                    if saved.get('schema') != 1:
                        raise ValueError('Неизвестный формат бэкапа')
                    self.change(saved['area'], restore=saved)
                elif choice == '5':
                    if input('Введите REBOOT > ') == 'REBOOT':
                        self.rpc('reboot')
                elif choice == '6':
                    for model, firmware in REPORTS.items():
                        print(model, firmware)
                    print('Публичные отчёты об исходном методе. Эта версия требует проверки на ТВ.')
            except (RuntimeError, ValueError, OSError, KeyError) as err:
                self.log('error', message=str(err))
                print('Ошибка', str(err))


def main():
    parser = argparse.ArgumentParser(description='Терминальное меню LG webOS через SSH')
    parser.add_argument('--host', help='IP телевизора')
    parser.add_argument('--key', type=Path, help='Скачанный ключ LG Developer Mode')
    parser.add_argument('--port', type=int, default=9922)
    parser.add_argument('--data', type=Path, default=Path.home() / '.lg-region-console')
    parser.add_argument('--demo', action='store_true', help='Меню и диагностика на симуляторе')
    args = parser.parse_args()
    if args.demo:
        args.host = '192.0.2.1'
        args.key = Path('demo-key')
        console = Console(args)
        state = {'area':3122}
        def demo_rpc(action, **params):
            console.log('demo', action=action, params=params)
            if action == 'read':
                return dict(state)
            if action == 'set':
                if state['area'] != params['expected']:
                    raise RuntimeError('Изменился исходный регион')
                state['area'] = params['target']
                return {'area':state['area'], 'verified':True}
            return {'demo':True, 'modelName':'SIMULATOR', 'firmwareVersion':'demo'}
        console.rpc = demo_rpc
        print('ДЕМО — состояние хранится в памяти до выхода.')
    else:
        if not args.host or not args.key:
            parser.error('Нужны --host и --key, либо --demo')
        ipaddress.ip_address(args.host)
        if not 1 <= args.port <= 65535 or not args.key.expanduser().is_file():
            parser.error('Проверьте порт и путь к ключу')
        if not shutil.which('ssh'):
            parser.error('Установите OpenSSH client')
        console = Console(args)
    print('Журнал', console.session)
    console.menu()


if __name__ == '__main__':
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print('\nЗавершено. Если запись прервана, перечитайте регион при следующем запуске.')
    except (ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
