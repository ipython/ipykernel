.. _index:

IPython Kernel Docs
===================

This contains minimal version-sensitive documentation for the IPython kernel package.
Most IPython kernel documentation is in the `IPython documentation <https://ipython.readthedocs.io/en/latest/>`_.

Contents:

.. toctree::
    :maxdepth: 1

    changelog
    API docs <api/modules>


Debugging library code
======================

To allow breakpoints and stepping in Python standard-library and third-party
library code, set the following in the active IPython profile's
``ipython_kernel_config.py`` file::

    c = get_config()
    c.Kernel.debug_just_my_code = False

This is the default. Set the trait to ``True`` to limit debugging to user
code, and restart the kernel after changing the configuration. The separate
``c.Kernel.filter_internal_frames`` setting (``True`` by default) controls
whether internal kernel frames are excluded from the debugger.


Indices and tables
==================

* :ref:`genindex`
* :ref:`modindex`
* :ref:`search`
