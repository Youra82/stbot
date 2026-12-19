# master_runner.py
import json
import subprocess
import sys
import os
import time

# Pfad anpassen, damit die utils importiert werden können
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = SCRIPT_DIR
sys.path.append(os.path.join(PROJECT_ROOT, 'src'))

from stbot.utils.exchange import Exchange
from stbot.utils.team_history import record_team, strategy_key
from stbot.utils.papier_boerse import zwilling_aktiv


def _speicher_frei_mb():
    """MemAvailable in MB (Linux); None, wenn unbekannt (dann keine Bremse)."""
    try:
        with open('/proc/meminfo') as f:
            for z in f:
                if z.startswith('MemAvailable:'):
                    return int(z.split()[1]) // 1024
    except Exception:
        return None
    return None


def _speicher_abwarten(log=print, mindest_mb=1000, max_warten_s=600):
    """Zwilling: nur starten, wenn genug Speicher frei ist (die Echtgeld-Spitze hat Vorrang). Wartet hoechstens
    max_warten_s; False = weiter knapp -> diese Strategie in diesem Lauf auslassen."""
    t0 = time.time()
    while True:
        frei = _speicher_frei_mb()
        if frei is None or frei >= mindest_mb:
            return True
        if time.time() - t0 >= max_warten_s:
            log(f"[ZWILLING] nur {frei} MB frei -- Strategie in diesem Lauf ausgelassen")
            return False
        time.sleep(10)


def _optimierung_laeuft(max_alter_h=12):
    """Name des Bots, dessen Optimierung gerade laeuft, sonst None. Sucht in allen Bot-Ordnern neben diesem (bis 3
    Ebenen tief, ohne versteckte Ordner wie .venv) nach frischen Marken ".*_in_progress" -- erkennt so auch neu
    hinzugekommene Bots. Aelter als 12 h = Rest eines abgebrochenen Laufs (z. B. OOM), zaehlt nicht. Laeuft eine
    Optimierung, setzt die Zwillingsrunde aus: Optimierer und Zwillinge sollen den MiniPC nie gleichzeitig belasten."""
    import glob
    import time as _t
    basis = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for muster in ('*', '*/*', '*/*/*'):
        for p in glob.glob(os.path.join(basis, muster, '.*_in_progress')):
            try:
                if _t.time() - os.path.getmtime(p) < max_alter_h * 3600:
                    return os.path.relpath(p, basis).split(os.sep)[0]
            except OSError:
                pass
    return None


def _zwilling_nacheinander(befehle, env_name, log=print, zeitlimit=300):
    """Papier-Zwilling: run.py je Strategie NACHEINANDER (immer nur ein Prozess, wartet aufs Ende) -- die
    Zwillingsrunde laeuft versetzt per eigenem Cron (master_runner.py --zwilling) und darf den MiniPC zur
    Viertelstunden-Spitze der Echtgeld-Laeufe nicht zusaetzlich belasten (OOM 09.12.2026)."""
    env = dict(os.environ, **{env_name: '1'})
    for name, cmd in befehle:
        log(f"[ZWILLING] {name}")
        if not _speicher_abwarten(log):
            continue
        try:
            subprocess.run(cmd, env=env, timeout=zeitlimit)
        except subprocess.TimeoutExpired:
            log(f"[ZWILLING] {name}: nach {zeitlimit}s abgebrochen")
        except Exception as e:
            log(f"[ZWILLING] {name}: Fehler {e}")


def _strategie_befehle(settings, python_executable, bot_runner_script):
    """(Symbol, Timeframe, Befehl) je Strategie -- dieselbe Auswahl wie die Echtgeld-Runde (fuer den Zwilling)."""
    live_settings = settings.get('live_trading_settings', {})
    if live_settings.get('use_auto_optimizer_results', False):
        f = os.path.join(SCRIPT_DIR, 'artifacts', 'results', 'optimization_results.json')
        strategy_list = json.load(open(f)).get('optimal_portfolio', []) if os.path.exists(f) else []
    else:
        strategy_list = live_settings.get('active_strategies', [])
    out = []
    for s in strategy_list:
        if isinstance(s, dict):
            if not s.get('active', True):
                continue
            symbol, timeframe, use_macd = s.get('symbol'), s.get('timeframe'), s.get('use_macd_filter', False)
        elif isinstance(s, str):
            cp = os.path.join(SCRIPT_DIR, 'src', 'stbot', 'strategy', 'configs', s)
            if not os.path.exists(cp):
                continue
            c = json.load(open(cp))
            symbol, timeframe, use_macd = c['market']['symbol'], c['market']['timeframe'], False
        else:
            continue
        if symbol and timeframe:
            out.append((symbol, timeframe, [python_executable, bot_runner_script, "--symbol", symbol,
                                            "--timeframe", timeframe, "--use_macd", str(use_macd)]))
    return out


def zwilling_main():
    """Nur der Papier-Zwilling ("echtgeld": {"aktiv": true, "zwilling": true}) -- eigener, versetzter Cron
    (master_runner.py --zwilling), Strategien nacheinander. Keine Optimizer, kein Tagesabgleich, kein Schluessel."""
    with open(os.path.join(SCRIPT_DIR, 'settings.json'), 'r') as f:
        settings = json.load(f)
    if not zwilling_aktiv(settings):
        return
    python_executable = os.path.join(SCRIPT_DIR, '.venv', 'bin', 'python3')
    bot_runner_script = os.path.join(SCRIPT_DIR, 'src', 'stbot', 'strategy', 'run.py')
    befehle = [(f"{s} ({tf})", tf, c) for s, tf, c in _strategie_befehle(settings, python_executable, bot_runner_script)]
    opt = _optimierung_laeuft()
    if opt:
        # Waehrend einer Optimierung nur Strategien mit frischem Kerzenschluss (20 min = MAX_SIGNAL_AGE im trade_manager)
        from zwilling_takt import waehrend_optimierung
        befehle = waehrend_optimierung(befehle, 20)
        if not befehle:
            print(f"[ZWILLING] Optimierung von {opt} laeuft -- Zwillingsrunde ausgesetzt", flush=True)
            return
        print(f"[ZWILLING] Optimierung von {opt} laeuft -- nur {len(befehle)} Strategie(n) mit frischem "
              f"Kerzenschluss", flush=True)
    _zwilling_nacheinander([(n, c) for n, _tf, c in befehle], 'STBOT_ZWILLING')

def main():
    """
    Der Master Runner für den StBot.
    - Liest die settings.json, um den Modus (Autopilot/Manuell) zu bestimmen.
    - Startet für jede als "active" markierte Strategie einen separaten run.py Prozess
      innerhalb der korrekten virtuellen Umgebung.
    """
    settings_file = os.path.join(SCRIPT_DIR, 'settings.json')
    optimization_results_file = os.path.join(SCRIPT_DIR, 'artifacts', 'results', 'optimization_results.json')
    
    # Pfad zum Bot-Runner (angepasst auf stbot Struktur)
    bot_runner_script = os.path.join(SCRIPT_DIR, 'src', 'stbot', 'strategy', 'run.py')
    secret_file = os.path.join(SCRIPT_DIR, 'secret.json')

    # Finde den exakten Pfad zum Python-Interpreter in der virtuellen Umgebung
    python_executable = os.path.join(SCRIPT_DIR, '.venv', 'bin', 'python3')
    if not os.path.exists(python_executable):
        print(f"Fehler: Python-Interpreter in der venv nicht gefunden unter {python_executable}")
        return

    print("=======================================================")
    print("StBot Master Runner v1.0")
    print("=======================================================")

    # Auto-Optimizer im Hintergrund prüfen und ggf. starten
    auto_opt_script = os.path.join(SCRIPT_DIR, 'auto_optimizer_scheduler.py')
    if os.path.exists(auto_opt_script):
        print("[Auto-Optimizer] Prüfe ob Optimierung fällig...")
        logs_dir = os.path.join(SCRIPT_DIR, 'logs')
        os.makedirs(logs_dir, exist_ok=True)
        subprocess.Popen(
            [python_executable, auto_opt_script],
            stdout=open(os.path.join(logs_dir, 'auto_optimizer_trigger.log'), 'a'),
            stderr=subprocess.STDOUT,
        )

    # Taeglicher Live-vs-Simulator-Abgleich im Hintergrund (prueft selbst, ob faellig)
    daily_check_script = os.path.join(SCRIPT_DIR, 'daily_live_vs_backtest_check.py')
    if os.path.exists(daily_check_script):
        logs_dir = os.path.join(SCRIPT_DIR, 'logs')
        os.makedirs(logs_dir, exist_ok=True)
        subprocess.Popen(
            [python_executable, daily_check_script],
            stdout=open(os.path.join(logs_dir, 'daily_live_vs_backtest_check.log'), 'a'),
            stderr=subprocess.STDOUT,
        )

    try:
        with open(settings_file, 'r') as f:
            settings = json.load(f)

        with open(secret_file, 'r') as f:
            secrets = json.load(f)

        # KORREKTUR: Suche nach 'stbot' statt 'jaegerbot'
        if not secrets.get('stbot'): 
            # Fallback für Tests, falls noch utbot2 drin steht
            if secrets.get('utbot2'):
                print("Info: Nutze 'utbot2' Schlüssel als Fallback.")
                account_key = 'utbot2'
            else:
                print("Fehler: Kein 'stbot'-Account in secret.json gefunden.")
                return
        else:
            account_key = 'stbot'

        main_account_config = secrets[account_key][0]

        print(f"Frage Kontostand für Account '{main_account_config.get('name', 'Standard')}' ab...")

        live_settings = settings.get('live_trading_settings', {})
        use_autopilot = live_settings.get('use_auto_optimizer_results', False)

        strategy_list = []
        if use_autopilot:
            print("Modus: Autopilot. Lese Strategien aus den Optimierungs-Ergebnissen...")
            if os.path.exists(optimization_results_file):
                with open(optimization_results_file, 'r') as f:
                    strategy_config = json.load(f)
                strategy_list = strategy_config.get('optimal_portfolio', [])
            else:
                print("Warnung: Keine Optimierungs-Ergebnisse gefunden. Bitte pipeline ausführen.")
        else:
            print("Modus: Manuell. Lese Strategien aus den manuellen Einstellungen...")
            strategy_list = live_settings.get('active_strategies', [])

        if not strategy_list:
            print("Keine aktiven Strategien zum Ausführen gefunden.")
            return

        print("=======================================================")

        started_keys = []
        for strategy_info in strategy_list:
            # 1. Fall: Strategie kommt aus manueller settings.json (Dict)
            if isinstance(strategy_info, dict):
                if not strategy_info.get("active", True):
                    continue
                
                symbol = strategy_info.get('symbol')
                timeframe = strategy_info.get('timeframe')
                # use_macd wird nur als Dummy übergeben für Kompatibilität
                use_macd = strategy_info.get('use_macd_filter', False)

            # 2. Fall: Strategie kommt aus optimization_results.json (String Dateiname)
            elif isinstance(strategy_info, str):
                # Format: config_BTCUSDTUSDT_1h.json
                # Wir müssen das parsen, um Symbol und Timeframe zu bekommen
                try:
                    # Entferne 'config_' und '.json'
                    clean_name = strategy_info.replace("config_", "").replace(".json", "")
                    # Teile am letzten Unterstrich (Trennung Symbol_Timeframe)
                    parts = clean_name.rsplit("_", 1)
                    if len(parts) != 2:
                        print(f"Warnung: Konnte Dateinamen nicht parsen: {strategy_info}")
                        continue
                    
                    symbol_raw = parts[0] # z.B. BTCUSDTUSDT
                    timeframe = parts[1]  # z.B. 1h
                    
                    # Versuche Symbol wiederherzustellen (etwas hacky, aber funktioniert meistens)
                    # Wir wissen, es endet auf USDTUSDT oder ähnlich.
                    # Besser: Wir laden die Config kurz, um sicherzugehen
                    config_path = os.path.join(SCRIPT_DIR, 'src', 'stbot', 'strategy', 'configs', strategy_info)
                    if os.path.exists(config_path):
                        with open(config_path, 'r') as cf:
                            c_data = json.load(cf)
                            symbol = c_data['market']['symbol']
                            # Timeframe ist in der Config
                            timeframe = c_data['market']['timeframe']
                    else:
                        print(f"Warnung: Config Datei fehlt: {config_path}")
                        continue
                    
                    use_macd = False # Bei optimierten Strategien irrelevant

                except Exception as e:
                    print(f"Fehler beim Parsen der Strategie {strategy_info}: {e}")
                    continue

            else:
                continue

            if not symbol or not timeframe:
                print(f"Warnung: Unvollständige Strategie-Info. Überspringe.")
                continue

            print(f"\n--- Starte Bot für: {symbol} ({timeframe}) ---")
            started_keys.append(strategy_key(symbol, timeframe))

            command = [
                python_executable,
                bot_runner_script,
                "--symbol", symbol,
                "--timeframe", timeframe,
                "--use_macd", str(use_macd)
            ]

            # Starte Prozess im Hintergrund, warte nicht auf Ende
            subprocess.Popen(command, env=dict(os.environ, STBOT_ZWILLING='0'))
            time.sleep(2) # Kurze Pause, um API-Rate-Limits beim Start zu schonen

        # Papier-Zwilling: NICHT hier, sondern versetzt per eigenem Cron (master_runner.py --zwilling)

        # Teamhistorie: welches Portfolio ab wann live lief (fuer Live-vs-Backtest-Abgleich)
        try:
            if record_team(started_keys, source='master_runner'):
                print(f"Teamhistorie: neues Team aufgezeichnet ({len(started_keys)} Strategien).")
        except Exception as e:
            print(f"Warnung: Teamhistorie nicht geschrieben: {e}")

    except FileNotFoundError as e:
        print(f"Fehler: Eine wichtige Datei wurde nicht gefunden: {e}")
    except Exception as e:
        print(f"Ein unerwarteter Fehler im Master Runner ist aufgetreten: {e}")

if __name__ == "__main__":
    if '--zwilling' in sys.argv:
        zwilling_main()
    else:
        main()
