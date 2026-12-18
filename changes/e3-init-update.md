- Run `stringline init --update` with the new release to refresh managed files
  in an estate or linked repository. Review the diff before committing.
- Full estate checks fail on Makefile, skill or exact release pin drift and
  warn on workflow drift. A major.minor pin mismatch points to the update command.
