class DictHelper:
    @staticmethod
    def _call(operation):
        from app.runtime.lifecycle import runtime
        return runtime.service(lambda r: operation(r.storage.configuration)).result()

    def set(self, dtype, key, value, note=""):
        if not dtype or not key or not value:
            return False
        return self._call(lambda repo: repo.set_dict(str(dtype), str(key), str(value), note))

    def get(self, dtype, key):
        if not dtype or not key:
            return ""
        row = self._call(lambda repo: repo.get_dict(str(dtype), str(key)))
        return row["value"] if row else ""

    def delete(self, dtype, key):
        if not dtype or not key:
            return False
        return self._call(lambda repo: repo.delete_dict(str(dtype), str(key)))

    def exists(self, dtype, key):
        if not dtype or not key:
            return False
        return self._call(lambda repo: repo.get_dict(str(dtype), str(key))) is not None
