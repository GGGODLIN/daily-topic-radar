import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / 'scripts/local-analysis/distill-weekly.sh'


class DistillContract(unittest.TestCase):
  def test_friction_observations_have_one_governance_exit(self):
    text = SOURCE.read_text()
    self.assertIn('根因、治理方案與人類拍板集中於既有 `/trial-review`', text)
    self.assertIn('不另建 H/M/L 或 pending-actions 的同一摩擦待辦', text)
    self.assertIn('一次性已解問題只留本報告', text)
    self.assertIn('模型觀察標 `agent-observation`，疑似加 `speculation`', text)
    for obsolete in ['漂移發現 = 修改提案', '候選 = 修正提案訊號', '修改提案指向的資產']:
      self.assertNotIn(obsolete, text)

  def test_workflow_discovery_and_success_evidence_steps_are_preserved(self):
    rel_source = subprocess.check_output(['git', '-C', str(ROOT), 'ls-files', '--full-name', str(SOURCE)], text=True).strip()
    original = subprocess.check_output(['git', '-C', str(ROOT), 'show', f'HEAD:{rel_source}'], text=True)
    current = SOURCE.read_text()
    section_a = re.compile(r'## Step 2.*?(?=## Step 6 —)', re.S)
    self.assertEqual(section_a.search(current).group(), section_a.search(original).group())
    section_d = re.compile(r'1\. 用 Step 1 回報.*?(?=\n完成後接 Step 7。)', re.S)
    self.assertEqual(section_d.search(current).group(), section_d.search(original).group())


  def test_step_one_stops_on_skip_or_failure(self):
    section = re.search(r'^## Step 1\b.*?^## Step 2\b', SOURCE.read_text(), re.M | re.S)
    self.assertIsNotNone(section, 'Step 1 must precede Step 2')
    block = re.search(r'^```bash\n(.*?)^```', section.group(), re.M | re.S)
    self.assertIsNotNone(block, 'Step 1 must define the helper sequence')
    skip = 'SD 卡不在，本週跳過：/Volumes/Test Archive'
    with tempfile.TemporaryDirectory() as temp:
      base = Path(temp)
      calls = base / 'calls'
      for helper, prefix in (('distill-errors.sh', 'ERRORS'), ('distill-extract.sh', 'EXTRACT')):
        (base / helper).write_text(
          f'printf "%s\\n" {helper} >> "$CALLS"\n'
          f'printf "%s\\n" "${prefix}_OUT"\n'
          f'exit "${prefix}_RC"\n'
        )
      production_dir = '/Users/linhancheng/code/social-info/scripts/local-analysis'
      self.assertIn(production_dir, block[1])
      shell = block[1].replace(production_dir, temp)
      for errors_out, errors_rc, extract_out, extract_rc, expected_calls, expected in (
        ('errors ready', 0, 'extract ready', 0, ['distill-errors.sh', 'distill-extract.sh'], 'errors ready\nextract ready\n'),
        (skip, 0, 'must not run', 0, ['distill-errors.sh'], skip + '\n'),
        ('errors ready', 0, skip, 0, ['distill-errors.sh', 'distill-extract.sh'], 'errors ready\n' + skip + '\n'),
        ('not published', 7, 'must not run', 0, ['distill-errors.sh'], ''),
        ('errors ready', 0, 'not published', 7, ['distill-errors.sh', 'distill-extract.sh'], 'errors ready\n'),
      ):
        with self.subTest(errors_out=errors_out, errors_rc=errors_rc, extract_out=extract_out, extract_rc=extract_rc):
          calls.write_text('')
          result = subprocess.run(['bash', '-c', shell], capture_output=True, text=True,
                                  env={**os.environ, 'CALLS': str(calls), 'ERRORS_OUT': errors_out,
                                       'ERRORS_RC': str(errors_rc), 'EXTRACT_OUT': extract_out,
                                       'EXTRACT_RC': str(extract_rc)})
          self.assertEqual(result.returncode, errors_rc or extract_rc, result.stderr)
          self.assertEqual(result.stdout, expected)
          self.assertEqual(calls.read_text().splitlines(), expected_calls)


if __name__ == '__main__':
  unittest.main()
